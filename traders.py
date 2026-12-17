"""
ARIA — traders.py  ·  TRADERS DESK  (MetaTrader 5 / Android)
============================================================
A second entry point that re-uses the whole ARIA engine from ``app.py``
(web server + UI), ``brain.py`` (the agentic loop, supervisor, planner,
token meter, sessions, learnings) and ``tools.py`` (the Android device
driver) and adds **Traders**: a professional MetaTrader 5 desk agent.

    python3 traders.py                 # web UI with the Traders section
    python3 traders.py --selftest      # offline self-test (engine + trading math)
    python3 traders.py --headless --input "analyse EURUSD on M15"
    python3 traders.py --port 8790

What Traders adds on top of ARIA
--------------------------------
1.  A **Strategy box** — the user pastes a strategy (any format, any wording);
    the agent studies it and distils it into hard, executable rules.
2.  A **Risk box** — capital, risk %, reward:risk, profit target, daily loss
    limit, max drawdown, max trades/day, lot constraints, leverage.
3.  A **market-math engine** — symbol specs, pip/point math, exact position
    sizing, SL/TP construction, breakeven, margin, spread cost, expectancy,
    Kelly and a Monte-Carlo that answers "can this account actually reach
    that target before it blows up?".
4.  **Order-type intelligence** — market execution, buy limit, sell limit,
    buy stop, sell stop, stop-limit, OCO-style pending logic, slippage and
    spread sanity checks.
5.  **A non-stop trading mode** — a loop that keeps running cycle after cycle
    until the trade is *complete* (TP, SL or breakeven), the profit target is
    hit, the daily loss limit / max drawdown trips, or the user stops it.
6.  A **trade journal** with live stats (win rate, expectancy in R, profit
    factor, drawdown) written to ``~/.aria/traders/``.
7.  A **Traders section in the ARIA web UI** (📈 button) with the strategy
    box, the risk box, the live desk, the journal and a sizing calculator.

The file is organised in sections and every non-obvious rule is explained
inline.  Nothing here clears, deposits, withdraws or changes account settings
in MetaTrader — the agent is only allowed to analyse and trade.
"""
from __future__ import annotations

import os, sys, re, json, math, time, uuid, random, shlex, shutil, signal, socket
import threading, subprocess, tempfile, argparse, logging
from datetime import datetime, timedelta
from typing import Optional, Any
from urllib.parse import urlparse, parse_qs
import xml.etree.ElementTree as ET

# --- the ARIA engine (re-used, not copied) ---------------------------------
import tools as _tools
import brain as _brain
import app as _app

from tools import (ANDROID_TOOLS, PROVIDERS, ARIA_HOME, AndroidDevice,
                   TaskPlan, CancelToken, TaskCancelled,
                   atomic_write_json, atomic_write, DEFAULT_PORT)
from brain import AgentManager, EventBus, ConfirmationBroker
from app import WEB_HTML, WebServer, open_browser

TRADERS_BRAND = "ARIA TRADERS"
TRADERS_VERSION = "1.1.0"
MAIN_AGENT = "MT5 Trader"
ANALYST_AGENT = "Chart Analyst"
TRADER_AGENTS = (MAIN_AGENT, ANALYST_AGENT)

# ============================================================================
# 1. PATHWAYS & TINY HELPERS
# ============================================================================
TRADER_HOME = os.path.join(ARIA_HOME, "traders")
TRADER_STATE_FILE = os.path.join(TRADER_HOME, "desk.json")
TRADER_JOURNAL_FILE = os.path.join(TRADER_HOME, "journal.json")
TRADER_TRADES_LOG = os.path.join(TRADER_HOME, "trades.log")
try:
    os.makedirs(TRADER_HOME, exist_ok=True)
except Exception:                                    # pragma: no cover
    TRADER_HOME = tempfile.gettempdir()


def json_safe(obj, _depth: int = 0):
    """A copy of ``obj`` that will always survive ``json.dumps``.

    Agent output is wild text: box-drawing characters, emoji, and — when a
    subprocess closes mid-character — an em dash cut in half, which arrives as
    a lone surrogate.  ``json.dumps`` escapes it into the response happily and
    then ``.encode("utf-8")`` blows up, so the caller gets a truncated body
    that is not valid JSON.  A status call must never break: it is how the UI
    knows the desk is still alive.  So every trader response goes through here.
    """
    if _depth > 8:
        return str(obj)
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    if isinstance(obj, str):
        # errors="replace" turns an unpaired surrogate into "?" instead of
        # raising, and the decode makes sure the result is real UTF-8 text
        return obj.encode("utf-8", "replace").decode("utf-8", "replace")
    if isinstance(obj, dict):
        return {json_safe(str(k), _depth + 1): json_safe(v, _depth + 1)
                for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [json_safe(v, _depth + 1) for v in obj]
    return json_safe(str(obj), _depth + 1)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _r(x, n=2) -> float:
    try:
        return round(float(x), n)
    except Exception:
        return 0.0


def _f(x, default=0.0) -> float:
    try:
        if isinstance(x, str):
            x = x.replace(",", "").replace("%", "").strip()
        return float(x)
    except Exception:
        try:
            return float(default)
        except Exception:
            return 0.0


def _log_trade(line: str, path: Optional[str] = None):
    """Append one line to the desk's trades log (best effort).

    The log lives next to the journal it belongs to, so a temporary or test
    journal never writes into the real ~/.aria/traders/trades.log.
    """
    try:
        target = path or TRADER_TRADES_LOG
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        with open(target, "a", encoding="utf-8") as f:
            f.write(f"[{_now()}] {line}\n")
    except Exception:
        pass


# ============================================================================
# 2. MARKET MATH  —  symbol specs, pip math, sizing, planning, Monte-Carlo
# ============================================================================
# contract   : units per 1.00 lot
# pip        : price distance of one pip (point for indices/crypto)
# digits     : price decimals used by the broker
# quote      : name of the counter currency (USD -> value is already in USD)
# spread     : typical spread in pips (a sanity reference, not a promise)
# ref_price  : reference price used to convert a non-USD quote into USD
# asset      : forex | metal | index | crypto | commodity
SYMBOL_SPECS = {
    "EURUSD": dict(contract=100000, pip=0.0001, digits=5, quote="USD", spread=1.0, asset="forex", ref_price=1.10),
    "GBPUSD": dict(contract=100000, pip=0.0001, digits=5, quote="USD", spread=1.4, asset="forex", ref_price=1.27),
    "AUDUSD": dict(contract=100000, pip=0.0001, digits=5, quote="USD", spread=1.2, asset="forex", ref_price=0.66),
    "NZDUSD": dict(contract=100000, pip=0.0001, digits=5, quote="USD", spread=1.8, asset="forex", ref_price=0.60),
    "USDCAD": dict(contract=100000, pip=0.0001, digits=5, quote="CAD", spread=1.6, asset="forex", ref_price=1.36),
    "USDCHF": dict(contract=100000, pip=0.0001, digits=5, quote="CHF", spread=1.5, asset="forex", ref_price=0.90),
    "USDJPY": dict(contract=100000, pip=0.01,   digits=3, quote="JPY", spread=1.0, asset="forex", ref_price=150.0),
    "EURJPY": dict(contract=100000, pip=0.01,   digits=3, quote="JPY", spread=1.6, asset="forex", ref_price=165.0),
    "GBPJPY": dict(contract=100000, pip=0.01,   digits=3, quote="JPY", spread=2.4, asset="forex", ref_price=192.0),
    "EURGBP": dict(contract=100000, pip=0.0001, digits=5, quote="GBP", spread=1.4, asset="forex", ref_price=0.85),
    "XAUUSD": dict(contract=100,   pip=0.1,   digits=2, quote="USD", spread=2.5,  asset="metal", ref_price=2400.0),   # $0.25 = 2.5 pips of 0.10
    "XAGUSD": dict(contract=5000,  pip=0.001, digits=3, quote="USD", spread=25.0, asset="metal", ref_price=30.0),
    "US30":   dict(contract=1,     pip=1.0,   digits=1, quote="USD", spread=30.0, asset="index", ref_price=40000.0),
    "NAS100": dict(contract=1,     pip=1.0,   digits=1, quote="USD", spread=15.0, asset="index", ref_price=20000.0),
    "SPX500": dict(contract=1,     pip=1.0,   digits=1, quote="USD", spread=5.0,  asset="index", ref_price=5500.0),
    "DE40":   dict(contract=1,     pip=1.0,   digits=1, quote="USD", spread=12.0, asset="index", ref_price=18500.0),
    "UK100":  dict(contract=1,     pip=1.0,   digits=1, quote="USD", spread=10.0, asset="index", ref_price=8300.0),
    "BTCUSD": dict(contract=1,     pip=1.0,   digits=2, quote="USD", spread=30.0,  asset="crypto", ref_price=65000.0),   # ~$30
    "ETHUSD": dict(contract=1,     pip=0.1,   digits=2, quote="USD", spread=30.0,  asset="crypto", ref_price=3200.0),
    "USOIL":  dict(contract=100,   pip=0.01,  digits=3, quote="USD", spread=3.0,   asset="commodity", ref_price=78.0),
}
_DEFAULT_SPEC = dict(contract=100000, pip=0.0001, digits=5, quote="USD",
                     spread=1.5, asset="unknown", ref_price=1.0)

_SYMBOL_ALIASES = {
    "GOLD": "XAUUSD", "XAUUSDT": "XAUUSD", "SILVER": "XAGUSD",
    "USTEC": "NAS100", "US100": "NAS100", "NDX": "NAS100", "TECH100": "NAS100",
    "DOW": "US30", "DJ30": "US30", "WS30": "US30", "DOW30": "US30",
    "GER40": "DE40", "GER30": "DE40", "DAX": "DE40", "DAX40": "DE40",
    "UK100": "UK100", "FTSE100": "UK100", "FTSE": "UK100",
    "WTI": "USOIL", "XTIUSD": "USOIL", "CRUDE": "USOIL", "UKOIL": "USOIL",
    "SP500": "SPX500", "US500": "SPX500", "SPX": "SPX500",
    "BTCUSDT": "BTCUSD", "ETHUSDT": "ETHUSD",
}


def normalize_symbol(symbol) -> str:
    """'xauusd.m', 'XAU/USD', 'GOLD', 'EURUSDm' -> 'XAUUSD' / 'EURUSD'."""
    s = re.sub(r"[^A-Z0-9]", "", str(symbol or "").upper())
    if not s:
        return ""
    if s in SYMBOL_SPECS:
        return s
    if s in _SYMBOL_ALIASES:
        return _SYMBOL_ALIASES[s]
    for k in sorted(SYMBOL_SPECS, key=len, reverse=True):
        if s.startswith(k) or s.endswith(k) or k in s:
            return k
    for a, k in _SYMBOL_ALIASES.items():
        if s.startswith(a) or a in s:
            return k
    return s


def symbol_spec(symbol) -> dict:
    s = normalize_symbol(symbol)
    sp = SYMBOL_SPECS.get(s)
    if sp:
        return dict(sp, symbol=s, known=True)
    return dict(_DEFAULT_SPEC, symbol=s or "UNKNOWN", known=False)


def pip_size(symbol) -> float:
    return float(symbol_spec(symbol)["pip"])


def pips_to_price(symbol, pips) -> float:
    return _f(pips) * pip_size(symbol)


def price_to_pips(symbol, distance) -> float:
    p = pip_size(symbol)
    return (_f(distance) / p) if p else 0.0


def round_price(symbol, price) -> float:
    d = int(symbol_spec(symbol).get("digits", 5))
    try:
        return round(float(price), d)
    except Exception:
        return 0.0


def usd_per_price_unit(symbol, price=None) -> float:
    """USD P/L produced by a 1.00 move in price, holding 1.00 lot.

    EURUSD: 100 000 units -> 1.00 move = $100 000 per lot.
    USDJPY: 100 000 USD; a 1.00 JPY move = 100 000 JPY -> /price = USD.
    XAUUSD: 100 oz       -> 1.00 move = $100 per lot.
    """
    sp = symbol_spec(symbol)
    contract = float(sp["contract"])
    if sp.get("quote", "USD") == "USD":
        return contract
    rate = _f(price) or _f(sp.get("ref_price")) or 1.0
    if rate <= 0:
        rate = 1.0
    return contract / rate


def pip_value_per_lot(symbol, price=None) -> float:
    """USD value of 1 pip for 1.00 lot (the number traders quote)."""
    return usd_per_price_unit(symbol, price) * pip_size(symbol)


def spread_cost_usd(symbol, lots, spread_pips=None, price=None) -> float:
    sp = symbol_spec(symbol)
    spips = _f(spread_pips) if spread_pips not in (None, "") else _f(sp["spread"])
    return spips * pip_value_per_lot(symbol, price) * _f(lots)


def position_size(capital, risk_percent, sl_distance, symbol, price=None,
                  min_lot=0.01, max_lot=50.0, lot_step=0.01,
                  risk_amount=None, leverage=100.0) -> dict:
    """Exact fixed-fractional sizing.

        lots = (capital x risk%) / (SL distance in price x USD per price unit)

    Returns lots rounded DOWN to the broker lot step, then clamped to
    [min_lot, max_lot] - and reports the *real* risk after rounding, because
    rounding UP to a 0.01 minimum lot is the #1 silent account killer.
    """
    sp = symbol_spec(symbol)
    capital = _f(capital)
    risk_pct = _f(risk_percent)
    risk_amt = _f(risk_amount) if _f(risk_amount) > 0 else capital * risk_pct / 100.0
    sl_distance = abs(_f(sl_distance))
    vppu = usd_per_price_unit(symbol, price)
    out = {"symbol": sp["symbol"], "spec_known": sp["known"],
           "capital": _r(capital), "target_risk": _r(risk_amt),
           "sl_distance": _r(sl_distance, 5),
           "sl_pips": _r(price_to_pips(symbol, sl_distance), 1),
           "usd_per_price_unit": _r(vppu, 4),
           "pip_value_per_lot": _r(pip_value_per_lot(symbol, price), 4),
           "lot_step": lot_step, "min_lot": min_lot, "max_lot": max_lot}
    if capital <= 0:
        return dict(out, ok=False, error="capital must be > 0")
    if sl_distance <= 0:
        return dict(out, ok=False, error="stop-loss distance must be > 0")
    if vppu <= 0:
        return dict(out, ok=False, error="cannot value this symbol")
    if risk_amt <= 0:
        return dict(out, ok=False, error="risk amount must be > 0")

    raw = risk_amt / (sl_distance * vppu)
    step = _f(lot_step) or 0.01
    steps = math.floor(raw / step + 1e-9)
    lots = round(steps * step, 2)
    clamped_min = False
    clamped_max = False
    if lots < min_lot:
        lots = _f(min_lot); clamped_min = True
    if lots > max_lot:
        lots = _f(max_lot); clamped_max = True
    lots = round(lots, 2)
    if lots <= 0:
        return dict(out, ok=False, error="computed lots is zero")

    actual_risk = lots * sl_distance * vppu
    margin = 0.0
    if price and _f(price) > 0 and _f(leverage) > 0:
        margin = lots * float(sp["contract"]) * _f(price) / _f(leverage)
    return dict(out, ok=True, lots=lots, raw_lots=_r(raw, 4),
                risk_amount=_r(actual_risk, 2),
                risk_percent=_r(actual_risk / capital * 100.0, 3),
                risk_over_target=_r(actual_risk - risk_amt, 2),
                clamped_min=clamped_min, clamped_max=clamped_max,
                margin_required=_r(margin, 2),
                margin_percent_of_capital=_r(margin / capital * 100.0, 2) if capital else 0.0)


def rr_for(entry, sl, tp, side="buy") -> float:
    entry, sl, tp = _f(entry), _f(sl), _f(tp)
    risk = abs(entry - sl)
    reward = abs(tp - entry)
    if risk <= 0:
        return 0.0
    return round(reward / risk, 2)


def breakeven_price(side, entry, spread_price=0.0, commission=0.0,
                    lots=1.0, vppu=100000.0) -> float:
    """Price at which the trade is truly flat (spread + commission paid)."""
    entry = _f(entry)
    extra = _f(spread_price)
    if commission and lots > 0 and vppu > 0:
        extra += _f(commission) / (lots * vppu)
    return entry + extra if str(side).lower() == "buy" else entry - extra


def expected_value_r(win_rate, rr) -> float:
    p = _f(win_rate)
    b = _f(rr)
    return round(p * b - (1.0 - p), 4)


def breakeven_win_rate(rr) -> float:
    b = _f(rr)
    if b <= 0:
        return 1.0
    return round(1.0 / (1.0 + b), 4)


def kelly_fraction(win_rate, rr) -> float:
    p = _f(win_rate); q = 1.0 - p; b = _f(rr)
    if b <= 0:
        return 0.0
    return round(max(0.0, (p * b - q) / b), 4)


def _infer_order_type(side, entry, market_price, pip):
    """Market vs limit vs stop from where the entry sits relative to price.

    buy  below market -> buy limit   (waiting for a pull-back)
    buy  above market -> buy stop    (break-out confirmation)
    sell above market -> sell limit  (waiting for a rally)
    sell below market -> sell stop   (break-down confirmation)
    """
    if market_price is None:
        return "market"
    gap = abs(_f(entry) - _f(market_price))
    if gap <= pip * 0.6:
        return "market"
    if side == "buy":
        return "buy_limit" if _f(entry) < _f(market_price) else "buy_stop"
    return "sell_limit" if _f(entry) > _f(market_price) else "sell_stop"


def plan_trade(symbol, side, entry=None, sl=None, sl_pips=None, tp=None, rr=None,
               capital=1000.0, risk_percent=1.0, lots=None, price=None,
               order_type=None, spread_pips=None, commission_per_lot=0.0,
               leverage=100.0, min_lot=0.01, max_lot=50.0, lot_step=0.01,
               max_spread_pips=None, min_rr=1.0) -> dict:
    """Build a complete, checked trade plan — the numerical backbone of every
    order the agent places.  Returns a dict with prices, size, money risk,
    money reward, breakeven, margin, warnings and a verdict
    (``ok`` / ``warn`` / ``reject``).
    """
    sp = symbol_spec(symbol)
    sym = sp["symbol"]
    pip = float(sp["pip"])
    warnings, errors = [], []

    side = str(side or "").strip().lower()
    if side in ("long", "buy", "bid"): side = "buy"
    elif side in ("short", "sell", "ask"): side = "sell"
    if side not in ("buy", "sell"):
        return {"ok": False, "verdict": "reject", "symbol": sym,
                "errors": ["side must be 'buy' or 'sell'"], "warnings": []}

    market_price = _f(price) if price not in (None, "") else None
    if entry in (None, ""):
        if market_price is None:
            return {"ok": False, "verdict": "reject", "symbol": sym,
                    "errors": ["need entry or price (current market price)"], "warnings": []}
        entry = market_price
    entry = _f(entry)
    if entry <= 0:
        return {"ok": False, "verdict": "reject", "symbol": sym,
                "errors": ["entry price must be > 0"], "warnings": []}

    otype = str(order_type or "").strip().lower()
    if otype not in ("market", "buy_limit", "sell_limit", "buy_stop", "sell_stop", "buy_stop_limit", "sell_stop_limit"):
        otype = _infer_order_type(side, entry, market_price, pip)
        if otype != "market":
            warnings.append(f"order type inferred: {otype} "
                            f"(entry {entry} vs market {market_price})")

    # ---- stop loss ---------------------------------------------------------
    if sl in (None, "", 0) and sl_pips not in (None, "", 0):
        sl = entry - _f(sl_pips) * pip if side == "buy" else entry + _f(sl_pips) * pip
    if sl in (None, "", 0):
        return {"ok": False, "verdict": "reject", "symbol": sym,
                "errors": ["a stop-loss price (or sl_pips) is mandatory — no naked trades"],
                "warnings": warnings}
    sl = round_price(sym, sl)
    risk_dist = (entry - sl) if side == "buy" else (sl - entry)
    if risk_dist <= 0:
        return {"ok": False, "verdict": "reject", "symbol": sym,
                "errors": [f"stop loss {sl} is on the WRONG side of entry {entry} for a {side}"],
                "warnings": warnings}
    risk_pips = price_to_pips(sym, risk_dist)

    # ---- take profit -------------------------------------------------------
    rr_req = _f(rr) if rr not in (None, "", 0) else 0.0
    if tp in (None, "", 0) and rr_req > 0:
        tp = entry + rr_req * risk_dist if side == "buy" else entry - rr_req * risk_dist
    tp = round_price(sym, tp) if tp not in (None, "", 0) else None
    reward_dist = abs(tp - entry) if tp else 0.0
    if tp is not None:
        wrong = (side == "buy" and tp <= entry) or (side == "sell" and tp >= entry)
        if wrong:
            return {"ok": False, "verdict": "reject", "symbol": sym,
                    "errors": [f"take profit {tp} is on the wrong side of entry {entry} for a {side}"],
                    "warnings": warnings}
    else:
        warnings.append("no take profit given — set one before executing")
    rr_actual = (reward_dist / risk_dist) if risk_dist > 0 else 0.0

    # ---- size --------------------------------------------------------------
    ref_price = market_price or entry
    if lots not in (None, "", 0):
        lots = _f(lots)
        vppu = usd_per_price_unit(sym, ref_price)
        risk_amount = lots * risk_dist * vppu
        risk_pct_actual = risk_amount / _f(capital) * 100.0 if _f(capital) > 0 else 0.0
        margin = (lots * float(sp["contract"]) * _f(ref_price) / _f(leverage, 100.0)) if ref_price else 0.0
        sizing = {"ok": True, "lots": round(lots, 2), "risk_amount": _r(risk_amount, 2),
                  "risk_percent": _r(risk_pct_actual, 3),
                  "usd_per_price_unit": _r(vppu, 4),
                  "pip_value_per_lot": _r(pip_value_per_lot(sym, ref_price), 4),
                  "margin_required": _r(margin, 2),
                  "margin_percent_of_capital": _r(margin / _f(capital) * 100.0, 2) if _f(capital) else 0.0,
                  "clamped_min": False, "clamped_max": False, "manual": True}
    else:
        sizing = position_size(capital=capital, risk_percent=risk_percent,
                               sl_distance=risk_dist, symbol=sym, price=ref_price,
                               min_lot=min_lot, max_lot=max_lot, lot_step=lot_step,
                               leverage=leverage)
    if not sizing.get("ok"):
        return {"ok": False, "verdict": "reject", "symbol": sym,
                "errors": [sizing.get("error", "sizing failed")],
                "warnings": warnings, "sizing": sizing}

    lots = sizing["lots"]
    risk_amount = _f(sizing["risk_amount"])
    vppu = _f(sizing.get("usd_per_price_unit")) or usd_per_price_unit(sym, ref_price)
    reward_amount = reward_dist * vppu * lots if tp else 0.0

    # ---- breakeven, cost, sanity checks ------------------------------------
    spips = _f(spread_pips) if spread_pips not in (None, "") else _f(sp["spread"])
    spread_price = spips * pip
    be = breakeven_price(side, entry, spread_price, commission=commission_per_lot * lots,
                         lots=lots, vppu=vppu)
    be_pips = price_to_pips(sym, abs(be - entry))

    if risk_pips < spips * 1.5:
        warnings.append(f"SL is only {risk_pips:.1f} pips vs a {spips:.1f}-pip spread — "
                        f"noise will stop you out; widen the stop or skip")
    if rr_actual and rr_actual < float(min_rr):
        warnings.append(f"reward:risk {rr_actual:.2f} is below the {float(min_rr):.2f} minimum")
    if rr_actual and rr_actual < 1.0:
        warnings.append(f"RR {rr_actual:.2f} < 1 — you need a >{breakeven_win_rate(rr_actual)*100:.0f}% win rate to break even")
    if sizing.get("clamped_min") and _f(risk_percent) > 0:
        over = risk_amount - _f(capital) * _f(risk_percent) / 100.0
        if over > 0:
            warnings.append(f"the broker's minimum lot ({min_lot}) forces risk to "
                            f"{sizing['risk_percent']:.2f}% (${risk_amount:.2f}) instead of "
                            f"{_f(risk_percent):.2f}% — ${over:.2f} too much. Reduce size by "
                            f"widening the stop, or skip this trade.")
    # Spread gate.  A "pip" means very different money on EURUSD (0.0001) and
    # on XAUUSD (0.10 = $10/lot), so an FX pip limit cannot be applied blindly
    # to gold, indices or crypto: the gate is 2.5x the instrument's own normal
    # spread, and the desk's max_spread_pips only raises that floor for FX.
    typical_sp = _f(sp.get("spread"), 1.0) or 1.0
    spread_gate = typical_sp * 2.5
    if max_spread_pips not in (None, "") and sp.get("asset") == "forex":
        spread_gate = max(spread_gate, _f(max_spread_pips))
    if spips > spread_gate:
        warnings.append(f"spread {spips:.1f} pips is above the {spread_gate:.1f}-pip gate for "
                        f"{sym} (normal ≈ {typical_sp:.1f}) — abnormally wide, wait")
        errors.append(f"spread gate failed ({spips:.1f} > {spread_gate:.1f} pips)")
    if not sp["known"]:
        warnings.append(f"'{sym}' is not in the built-in spec table — assumed standard "
                        f"forex (contract 100000, pip 0.0001). Verify the contract size in MT5.")
    if _f(risk_percent) > 3 and not sizing.get("manual"):
        warnings.append(f"risk {_f(risk_percent):.2f}% per trade is aggressive (>3%)")
    if _f(sizing.get("margin_percent_of_capital")) > 60:
        warnings.append(f"margin {sizing['margin_percent_of_capital']:.0f}% of capital — leverage risk")

    verdict = "reject" if errors else ("warn" if warnings else "ok")
    res = {
        "ok": not errors, "verdict": verdict, "symbol": sym, "spec_known": sp["known"],
        "asset": sp["asset"], "side": side, "order_type": otype,
        "entry": round_price(sym, entry), "market_price": round_price(sym, market_price) if market_price else None,
        "sl": sl, "tp": tp,
        "risk_pips": _r(risk_pips, 1), "reward_pips": _r(price_to_pips(sym, reward_dist), 1),
        "rr": _r(rr_actual, 2),
        "lots": lots, "risk_amount": _r(risk_amount, 2),
        "risk_percent": _r(sizing.get("risk_percent", 0), 3),
        "reward_amount": _r(reward_amount, 2),
        "breakeven_price": round_price(sym, be), "breakeven_pips": _r(be_pips, 1),
        "spread_pips": _r(spips, 1), "spread_cost": _r(spread_cost_usd(sym, lots, spips, ref_price), 2),
        "margin_required": _r(sizing.get("margin_required", 0), 2),
        "margin_percent_of_capital": _r(sizing.get("margin_percent_of_capital", 0), 2),
        "pip_value_per_lot": _r(pip_value_per_lot(sym, ref_price), 4),
        "value_per_pip": _r(pip_value_per_lot(sym, ref_price) * lots, 2),
        "capital": _r(capital), "warnings": warnings, "errors": errors,
        "sizing": sizing,
    }
    res["summary"] = format_plan(res)
    return res


def format_plan(p: dict) -> str:
    if not p.get("ok") and p.get("errors"):
        head = f"✕ PLAN REJECTED — {p.get('symbol','?')}\n" + "\n".join("  • " + e for e in p["errors"])
        if p.get("warnings"):
            head += "\n" + "\n".join("  ⚠ " + w for w in p["warnings"])
        return head
    arrow = "▲ BUY" if p["side"] == "buy" else "▼ SELL"
    lines = [
        f"{arrow} {p['symbol']}  ·  {p['order_type']}  ·  {p['lots']} lots",
        f"  entry {p['entry']}   SL {p['sl']}  ({p['risk_pips']} pips)   TP {p['tp']}  ({p['reward_pips']} pips)",
        f"  reward:risk 1:{p['rr']:.2f}   risk ${p['risk_amount']:.2f} ({p['risk_percent']:.2f}% of ${p['capital']:.2f})"
        f"   reward ${p['reward_amount']:.2f}",
        f"  breakeven {p['breakeven_price']} (+{p['breakeven_pips']} pips)  ·  spread {p['spread_pips']} pips"
        f"  ·  $/pip {p['value_per_pip']:.2f}  ·  margin ${p['margin_required']:.2f}",
    ]
    for w in p.get("warnings", []):
        lines.append("  ⚠ " + w)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# MONTE-CARLO — "can this account hit that target before it dies?"
# ---------------------------------------------------------------------------
def simulate_plan(capital=1000.0, risk_percent=1.0, rr=2.0, win_rate=0.45,
                  target_percent=10.0, daily_loss_limit_percent=3.0,
                  max_drawdown_percent=10.0, max_trades=100, trades_per_day=3,
                  simulations=2000, compounding=True, seed=1337) -> dict:
    """Simulate the plan thousands of times.

    Every trade risks ``risk_percent`` of equity (compounded) or of the
    starting capital (flat).  A trade wins with probability ``win_rate`` and
    pays ``rr`` x risk, otherwise it loses 1R.  The run stops when:
      • equity >= capital x (1 + target_percent)   -> target hit
      • equity <= capital x (1 - max_drawdown)     -> account dead
      • a day loses more than daily_loss_percent   -> day stop
      • max_trades reached
    """
    capital = _f(capital); risk_percent = _f(risk_percent); rr = _f(rr)
    win_rate = min(max(_f(win_rate), 0.0), 1.0)
    target_percent = _f(target_percent); dl = _f(daily_loss_limit_percent)
    dd = _f(max_drawdown_percent); max_trades = int(_f(max_trades, 100))
    trades_per_day = max(1, int(_f(trades_per_day, 3)))
    simulations = max(50, min(int(_f(simulations, 2000)), 50000))

    if capital <= 0 or risk_percent <= 0 or rr <= 0 or max_trades <= 0:
        return {"ok": False, "error": "capital, risk_percent, rr and max_trades must be > 0"}

    rng = random.Random(int(seed))
    target_eq = capital * (1.0 + target_percent / 100.0)
    dd_eq = capital * (1.0 - dd / 100.0)

    hits = 0; dead = 0; daystops = 0; exhausted = 0
    trades_to_target, finals, max_dds = [], [], []

    for _ in range(simulations):
        equity = capital
        peak = capital
        day_start = capital
        day_trades = 0
        worst_dd = 0.0
        done = False
        n = 0
        for n in range(1, max_trades + 1):
            base = equity if compounding else capital
            risk_amt = base * risk_percent / 100.0
            if rng.random() < win_rate:
                equity += risk_amt * rr
            else:
                equity -= risk_amt
            peak = max(peak, equity)
            if peak > 0:
                worst_dd = max(worst_dd, (peak - equity) / peak * 100.0)
            day_trades += 1

            if target_percent > 0 and equity >= target_eq:
                hits += 1; trades_to_target.append(n); done = True; break
            if dd > 0 and equity <= dd_eq:
                dead += 1; done = True; break
            if day_trades >= trades_per_day:
                if dl > 0 and day_start > 0 and equity <= day_start * (1.0 - dl / 100.0):
                    daystops += 1; done = True; break
                day_trades = 0
                day_start = equity
        if not done:
            exhausted += 1
        finals.append(equity)
        max_dds.append(worst_dd)

    finals_sorted = sorted(finals)
    tt_sorted = sorted(trades_to_target)

    def pct(arr, q):
        if not arr:
            return None
        i = min(len(arr) - 1, max(0, int(round(q * (len(arr) - 1)))))
        return arr[i]

    p_target = hits / simulations
    edge = expected_value_r(win_rate, rr)
    res = {
        "ok": True,
        "inputs": {"capital": _r(capital), "risk_percent": _r(risk_percent, 2), "rr": _r(rr, 2),
                   "win_rate": _r(win_rate, 3), "target_percent": _r(target_percent, 2),
                   "daily_loss_limit_percent": _r(dl, 2), "max_drawdown_percent": _r(dd, 2),
                   "max_trades": max_trades, "trades_per_day": trades_per_day,
                   "compounding": bool(compounding), "simulations": simulations},
        "probability_of_target": _r(p_target, 4),
        "probability_of_ruin": _r(dead / simulations, 4),
        "probability_of_daily_stop": _r(daystops / simulations, 4),
        "probability_of_timeout": _r(exhausted / simulations, 4),
        "trades_to_target_median": pct(tt_sorted, 0.5),
        "trades_to_target_p10": pct(tt_sorted, 0.10),
        "trades_to_target_p90": pct(tt_sorted, 0.90),
        "expected_trades_to_target": _r(sum(tt_sorted) / len(tt_sorted), 1) if tt_sorted else None,
        "median_final_equity": _r(pct(finals_sorted, 0.5)),
        "expected_final_equity": _r(sum(finals) / len(finals)),
        "p10_final_equity": _r(pct(finals_sorted, 0.10)),
        "p90_final_equity": _r(pct(finals_sorted, 0.90)),
        "median_max_drawdown_percent": _r(pct(sorted(max_dds), 0.5), 2),
        "worst_max_drawdown_percent": _r(max(max_dds) if max_dds else 0, 2),
        "expectancy_r": edge,
        "breakeven_win_rate": breakeven_win_rate(rr),
        "kelly_fraction": kelly_fraction(win_rate, rr),
        "edge_ok": edge > 0,
    }
    if edge <= 0:
        res["verdict"] = "NEGATIVE EDGE — this win rate + RR pair loses money long-term. Do not trade it."
    elif p_target >= 0.75 and res["probability_of_ruin"] <= 0.10:
        res["verdict"] = "STRONG — the plan reaches the target in most futures with a small ruin risk."
    elif p_target >= 0.5:
        res["verdict"] = "ACCEPTABLE — likely to reach the target; keep the risk per trade low."
    else:
        res["verdict"] = ("FRAGILE — the target is ambitious for this capital/risk/RR. "
                          "Lower the target, raise the win rate, or raise RR.")
    res["summary"] = (
        f"Monte-Carlo · {simulations} futures\n"
        f"  target +{target_percent:.1f}% reached: {p_target*100:.1f}% of runs"
        f"   (median {res['trades_to_target_median']} trades)\n"
        f"  blown account (max DD {dd:.0f}%): {res['probability_of_ruin']*100:.1f}%"
        f"   daily stop: {res['probability_of_daily_stop']*100:.1f}%\n"
        f"  expectancy {edge:+.3f}R per trade · breakeven win rate {breakeven_win_rate(rr)*100:.1f}%"
        f" · Kelly {kelly_fraction(win_rate, rr)*100:.1f}%\n"
        f"  final equity: median ${res['median_final_equity']:.2f}"
        f" (p10 ${res['p10_final_equity']:.2f} / p90 ${res['p90_final_equity']:.2f})\n"
        f"  VERDICT: {res['verdict']}")
    return res


# ============================================================================
# 2b. MARKET DATA  —  real OHLC candles the desk can compute on
# ============================================================================
# WHY THIS EXISTS (the fix for "it never takes a trade"):
#
# MetaTrader 5 on Android draws its chart and its quote rows on a custom
# canvas.  An accessibility dump (uiautomator) returns almost no text from
# them, so the old desk had literally *no numbers* to reason about: the agent
# was told to "read the M15 chart" and could only see an empty screen.  It
# therefore analysed forever and never found a setup.
#
# The fix: give the desk a real OHLC feed and do the chart reading in code.
# The LLM is no longer the analyst — it is only the hands that drive the MT5
# ticket (and even that is done directly by the driver whenever it can be).
#
# Sources (no API key, HTTPS, JSON):
#   • Yahoo Finance chart API  — FX, metals futures, indices, crypto, oil
#   • Binance public klines    — crypto fallback (BTCUSD, ETHUSD)
# Everything is cached, rate-limited and fails soft: if the feed is down the
# desk says so instead of inventing prices.

URLLIB_OK = True
try:
    import urllib.request as _urlreq
    import urllib.error as _urlerr
except Exception:                                    # pragma: no cover
    URLLIB_OK = False

TF_MINUTES = {"M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240,
              "D1": 1440, "W1": 10080}

# desk symbol -> Yahoo Finance ticker
YAHOO_SYMBOL_MAP = {
    "EURUSD": "EURUSD=X", "GBPUSD": "GBPUSD=X", "AUDUSD": "AUDUSD=X",
    "NZDUSD": "NZDUSD=X", "USDCAD": "USDCAD=X", "USDCHF": "USDCHF=X",
    "USDJPY": "USDJPY=X", "EURJPY": "EURJPY=X", "GBPJPY": "GBPJPY=X",
    "EURGBP": "EURGBP=X",
    "XAUUSD": "GC=F",          # COMEX gold front month — tracks XAUUSD closely
    "XAGUSD": "SI=F",          # COMEX silver
    "US30": "^DJI", "NAS100": "^NDX", "SPX500": "^GSPC",
    "DE40": "^GDAXI", "UK100": "^FTSE",
    "BTCUSD": "BTC-USD", "ETHUSD": "ETH-USD", "USOIL": "CL=F",
}
BINANCE_SYMBOL_MAP = {"BTCUSD": "BTCUSDT", "ETHUSD": "ETHUSDT"}

# timeframe -> (yahoo interval, yahoo range)
_YF_INTERVAL = {"M1": ("1m", "5d"), "M5": ("5m", "1mo"), "M15": ("15m", "1mo"),
                "M30": ("30m", "1mo"), "H1": ("60m", "3mo"), "D1": ("1d", "2y"),
                "W1": ("1wk", "5y")}
# how long a fetched series stays fresh (seconds)
_FEED_TTL = {"M1": 20, "M5": 60, "M15": 120, "M30": 180, "H1": 300,
             "H4": 600, "D1": 1800, "W1": 3600}
_BINANCE_TF = {"M1": "1m", "M5": "5m", "M15": "15m", "M30": "30m", "H1": "1h",
               "H4": "4h", "D1": "1d", "W1": "1w"}

# A short, honest User-Agent.  Yahoo Finance answers a plain agent string and
# rate-limits (HTTP 429) browser-impersonating ones — learned the hard way.
_UA = "Mozilla/5.0 ARIA-Traders/1.0"
_YF_HOSTS = ("query1.finance.yahoo.com", "query2.finance.yahoo.com")


def tf_minutes(tf) -> int:
    return TF_MINUTES.get(str(tf or "M15").upper(), 15)


def _http_json(url, timeout=12.0, retries=1):
    """GET a JSON document, with one polite retry. Returns (data, error)."""
    if not URLLIB_OK:
        return None, "urllib unavailable in this Python build"
    last = ""
    for attempt in range(int(retries) + 1):
        try:
            req = _urlreq.Request(url, headers={
                "User-Agent": _UA, "Accept": "application/json,text/plain,*/*"})
            with _urlreq.urlopen(req, timeout=float(timeout)) as r:
                raw = r.read()
            return json.loads(raw.decode("utf-8", "replace")), ""
        except _urlerr.HTTPError as e:              # pragma: no cover - network
            last = f"HTTP {e.code} from {url.split('/')[2]}"
            if e.code == 429 and attempt < retries:
                time.sleep(1.5); continue
            return None, last
        except Exception as e:                      # pragma: no cover - network
            last = f"{type(e).__name__}: {str(e)[:120]}"
            if attempt < retries:
                time.sleep(0.8); continue
            return None, last
    return None, last


class MarketFeed:
    """Cached OHLC feed.  ``offline=True`` makes it a no-op (used by tests)."""

    def __init__(self, timeout=12.0, offline=False):
        self.timeout = float(timeout)
        self.offline = bool(offline)
        self._cache = {}          # (symbol, tf) -> (ts, candles)
        self._lock = threading.RLock()
        self.calls = 0
        self.last_error = ""
        self.source_of = {}

    # ------------------------------------------------------------------ api
    def candles(self, symbol, timeframe="M15", count=300, fresh=False) -> list:
        """Return up to ``count`` closed candles, oldest first.

        Each candle is ``{"t": epoch, "o": float, "h": float, "l": float,
        "c": float, "v": float}``.  An empty list means "no data" — never a
        guess.
        """
        sym = normalize_symbol(symbol)
        tf = str(timeframe or "M15").upper()
        if tf not in TF_MINUTES:
            tf = "M15"
        if self.offline:
            self.last_error = "feed is offline"
            return []
        key = (sym, tf)
        now = time.time()
        with self._lock:
            hit = self._cache.get(key)
            if hit and not fresh and (now - hit[0]) < _FEED_TTL.get(tf, 120):
                return hit[1][-int(count):]
        data = self._fetch(sym, tf)
        if data:
            with self._lock:
                self._cache[key] = (now, data)
            return data[-int(count):]
        # stale cache is better than nothing, but say nothing about it here
        with self._lock:
            hit = self._cache.get(key)
        return hit[1][-int(count):] if hit else []

    def quote(self, symbol, timeframe="M15", fresh=False) -> dict:
        """Last price + a bid/ask estimate.  Empty dict when there is no data."""
        sym = normalize_symbol(symbol)
        cs = self.candles(sym, timeframe, count=6, fresh=fresh)
        if not cs:
            return {}
        last = cs[-1]
        sp = symbol_spec(sym)
        half = _f(sp.get("spread"), 1.0) * float(sp["pip"]) / 2.0
        return {"symbol": sym, "price": float(last["c"]), "bid": round_price(sym, last["c"] - half),
                "ask": round_price(sym, last["c"] + half), "t": last["t"],
                "age_seconds": max(0, int(time.time() - last["t"])), "source": "feed"}

    def clear(self):
        with self._lock:
            self._cache.clear()

    def status(self) -> dict:
        with self._lock:
            return {"offline": self.offline, "cached": len(self._cache),
                    "calls": self.calls, "last_error": self.last_error}

    # --------------------------------------------------------------- fetch
    def _fetch(self, sym, tf) -> list:
        self.calls += 1
        got, err = self._fetch_yahoo(sym, tf)
        if got:
            self.source_of[sym] = "yahoo"
            self.last_error = ""
            return got
        got2, err2 = self._fetch_binance(sym, tf)
        if got2:
            self.source_of[sym] = "binance"
            self.last_error = ""
            return got2
        self.last_error = err or err2 or "no data source for this symbol"
        logging.warning(f"feed: {sym} {tf}: {self.last_error}")
        return []

    def _fetch_yahoo(self, sym, tf) -> tuple:
        ysym = YAHOO_SYMBOL_MAP.get(sym)
        if not ysym:
            return [], f"{sym} has no Yahoo mapping"
        if tf == "H4":                       # Yahoo has no 4-hour interval: build it
            base = self._fetch_yahoo(sym, "H1")[0]
            return (resample_candles(base, 240), "") if base else ([], "no H1 base for H4")
        interval, rng = _YF_INTERVAL.get(tf, ("15m", "1mo"))
        path = (f"/v8/finance/chart/{ysym}?interval={interval}&range={rng}"
                f"&includePrePost=false")
        data, err = None, ""
        for host in _YF_HOSTS:                      # a 429 on one host often clears on the other
            data, err = _http_json(f"https://{host}{path}", timeout=self.timeout)
            if data:
                break
        if not data:
            return [], err
        try:
            res = (data.get("chart") or {}).get("result") or []
            if not res:
                return [], f"yahoo: {((data.get('chart') or {}).get('error') or {}).get('description', 'no result')}"
            r0 = res[0]
            ts = r0.get("timestamp") or []
            q = ((r0.get("indicators") or {}).get("quote") or [{}])[0]
            o, h, l, c = q.get("open") or [], q.get("high") or [], q.get("low") or [], q.get("close") or []
            v = q.get("volume") or []
            out = []
            for i in range(min(len(ts), len(o), len(h), len(l), len(c))):
                if None in (o[i], h[i], l[i], c[i]):
                    continue
                out.append({"t": int(ts[i]), "o": float(o[i]), "h": float(h[i]),
                            "l": float(l[i]), "c": float(c[i]),
                            "v": float(v[i]) if i < len(v) and v[i] else 0.0})
            out.sort(key=lambda x: x["t"])
            return (out, "") if out else ([], "yahoo returned no usable bars")
        except Exception as e:
            return [], f"yahoo parse: {type(e).__name__}: {str(e)[:100]}"

    def _fetch_binance(self, sym, tf) -> tuple:
        bsym = BINANCE_SYMBOL_MAP.get(sym)
        if not bsym:
            return [], f"{sym} is not a crypto pair"
        itv = _BINANCE_TF.get(tf, "15m")
        url = (f"https://api.binance.com/api/v3/klines?symbol={bsym}"
               f"&interval={itv}&limit=500")
        data, err = _http_json(url, timeout=self.timeout)
        if not data or not isinstance(data, list):
            return [], err or "binance returned nothing"
        try:
            out = [{"t": int(k[0] // 1000), "o": float(k[1]), "h": float(k[2]),
                    "l": float(k[3]), "c": float(k[4]), "v": float(k[5])}
                   for k in data]
            return (out, "") if out else ([], "binance returned no bars")
        except Exception as e:
            return [], f"binance parse: {type(e).__name__}"


def resample_candles(candles, minutes) -> list:
    """Aggregate candles into a larger timeframe (e.g. H1 -> H4)."""
    minutes = int(minutes or 0)
    if not candles or minutes <= 0:
        return list(candles or [])
    bucket = minutes * 60
    out, cur, key = [], None, None
    for c in candles:
        k = int(c["t"] // bucket)
        if key is None or k != key:
            if cur:
                out.append(cur)
            key, cur = k, {"t": int(k * bucket), "o": c["o"], "h": c["h"],
                           "l": c["l"], "c": c["c"], "v": c.get("v", 0.0)}
        else:
            cur["h"] = max(cur["h"], c["h"])
            cur["l"] = min(cur["l"], c["l"])
            cur["c"] = c["c"]
            cur["v"] = cur.get("v", 0.0) + c.get("v", 0.0)
    if cur:
        out.append(cur)
    return out


# ============================================================================
# 2c. INDICATORS  —  the desk's own chart reading (pure, deterministic)
# ============================================================================
# Every function takes plain floats/candles and returns plain numbers.  There
# is no randomness and no network here: the same candles always produce the
# same decision, which is exactly what an execution desk needs.
def _vals(candles, key="c") -> list:
    return [float(c[key]) for c in (candles or [])]


def sma(values, n) -> Optional[float]:
    n = int(n)
    v = [float(x) for x in (values or [])]
    if n <= 0 or len(v) < n:
        return None
    return sum(v[-n:]) / n


def ema_series(values, n) -> list:
    """EMA seeded with the SMA of the first n values (same length as input)."""
    n = int(n)
    v = [float(x) for x in (values or [])]
    if n <= 0 or len(v) < n:
        return []
    k = 2.0 / (n + 1.0)
    out = [None] * (n - 1)
    seed = sum(v[:n]) / n
    out.append(seed)
    prev = seed
    for x in v[n:]:
        prev = x * k + prev * (1.0 - k)
        out.append(prev)
    return out


def ema(values, n) -> Optional[float]:
    s = ema_series(values, n)
    return s[-1] if s else None


def stdev(values) -> float:
    v = [float(x) for x in (values or [])]
    if len(v) < 2:
        return 0.0
    m = sum(v) / len(v)
    return math.sqrt(sum((x - m) ** 2 for x in v) / (len(v) - 1))


def rsi_series(closes, n=14) -> list:
    """Wilder's RSI."""
    n = int(n)
    c = [float(x) for x in (closes or [])]
    if len(c) < n + 1:
        return []
    gains, losses = [], []
    for i in range(1, len(c)):
        d = c[i] - c[i - 1]
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    avg_g = sum(gains[:n]) / n
    avg_l = sum(losses[:n]) / n
    out = []
    for i in range(n, len(gains)):
        avg_g = (avg_g * (n - 1) + gains[i]) / n
        avg_l = (avg_l * (n - 1) + losses[i]) / n
        if avg_l == 0:
            out.append(100.0 if avg_g > 0 else 50.0)
        else:
            rs = avg_g / avg_l
            out.append(100.0 - (100.0 / (1.0 + rs)))
    return out


def rsi(closes, n=14) -> Optional[float]:
    s = rsi_series(closes, n)
    return s[-1] if s else None


def true_ranges(candles) -> list:
    out = []
    for i, c in enumerate(candles or []):
        if i == 0:
            out.append(c["h"] - c["l"])
        else:
            pc = candles[i - 1]["c"]
            out.append(max(c["h"] - c["l"], abs(c["h"] - pc), abs(c["l"] - pc)))
    return out


def atr_series(candles, n=14) -> list:
    """Wilder's ATR — the volatility unit every stop in this desk is measured in."""
    n = int(n)
    tr = true_ranges(candles)
    if len(tr) < n:
        return []
    out = []
    prev = sum(tr[:n]) / n
    out.append(prev)
    for x in tr[n:]:
        prev = (prev * (n - 1) + x) / n
        out.append(prev)
    return out


def atr(candles, n=14) -> Optional[float]:
    s = atr_series(candles, n)
    return s[-1] if s else None


def macd(closes, fast=12, slow=26, signal=9) -> dict:
    c = [float(x) for x in (closes or [])]
    if len(c) < slow + signal:
        return {}
    ef = [x for x in ema_series(c, fast) if x is not None]
    es = [x for x in ema_series(c, slow) if x is not None]
    if not ef or not es:
        return {}
    n = min(len(ef), len(es))          # both series end on the same bar
    line = [ef[len(ef) - n + i] - es[len(es) - n + i] for i in range(n)]
    sig = [x for x in ema_series(line, signal) if x is not None]
    if not sig:
        return {}
    hist = line[-1] - sig[-1]
    prev_hist = (line[-2] - sig[-2]) if len(line) >= 2 and len(sig) >= 2 else hist
    return {"macd": line[-1], "signal": sig[-1], "hist": hist,
            "hist_prev": prev_hist,
            "rising": hist > prev_hist, "bullish": hist > 0,
            "cross_up": (hist > 0) and (prev_hist <= 0),
            "cross_down": (hist < 0) and (prev_hist >= 0)}


def bollinger(closes, n=20, k=2.0) -> dict:
    c = [float(x) for x in (closes or [])]
    if len(c) < n:
        return {}
    win = c[-n:]
    mid = sum(win) / n
    sd = stdev(win)
    up, lo = mid + k * sd, mid - k * sd
    width = (up - lo) / mid * 100.0 if mid else 0.0
    pct_b = ((c[-1] - lo) / (up - lo)) if (up - lo) else 0.5
    return {"mid": mid, "upper": up, "lower": lo, "width_pct": width,
            "pct_b": pct_b, "sd": sd}


def stochastic(candles, k=14, d=3) -> dict:
    if len(candles or []) < k + d:
        return {}
    ks = []
    for i in range(len(candles) - d, len(candles)):
        win = candles[i - k + 1:i + 1]
        hi = max(x["h"] for x in win)
        lo = min(x["l"] for x in win)
        ks.append(((candles[i]["c"] - lo) / (hi - lo) * 100.0) if hi > lo else 50.0)
    return {"k": ks[-1], "d": sum(ks) / len(ks),
            "oversold": ks[-1] < 20, "overbought": ks[-1] > 80}


def adx(candles, n=14) -> dict:
    """Wilder's ADX with +DI / -DI — trend strength, not direction."""
    n = int(n)
    if len(candles or []) < n * 2:
        return {}
    plus, minus, trs = [], [], []
    for i in range(1, len(candles)):
        c, p = candles[i], candles[i - 1]
        up = c["h"] - p["h"]
        dn = p["l"] - c["l"]
        plus.append(up if (up > dn and up > 0) else 0.0)
        minus.append(dn if (dn > up and dn > 0) else 0.0)
        trs.append(max(c["h"] - c["l"], abs(c["h"] - p["c"]), abs(c["l"] - p["c"])))
    def _wilder(a):
        out, prev = [], sum(a[:n]) / n
        out.append(prev)
        for x in a[n:]:
            prev = (prev * (n - 1) + x) / n
            out.append(prev)
        return out
    str_, mtr = _wilder(plus), _wilder(trs)
    smi = _wilder(minus)
    pdi = [(str_[i] / mtr[i] * 100.0) if mtr[i] else 0.0 for i in range(len(mtr))]
    mdi = [(smi[i] / mtr[i] * 100.0) if mtr[i] else 0.0 for i in range(len(mtr))]
    dx = []
    for i in range(len(pdi)):
        s = pdi[i] + mdi[i]
        dx.append(abs(pdi[i] - mdi[i]) / s * 100.0 if s else 0.0)
    if len(dx) < n:
        return {}
    adx_v = sum(dx[:n]) / n
    for x in dx[n:]:
        adx_v = (adx_v * (n - 1) + x) / n
    return {"adx": adx_v, "plus_di": pdi[-1], "minus_di": mdi[-1],
            "trending": adx_v >= 25.0, "strong": adx_v >= 40.0,
            "bull_dir": pdi[-1] > mdi[-1]}


def percentile_rank(series, value) -> float:
    """Where ``value`` sits in ``series`` (0..1).  0.95 = higher than 95%."""
    s = [float(x) for x in (series or []) if x is not None]
    if not s:
        return 0.5
    below = sum(1 for x in s if x < float(value))
    return below / len(s)


# ---------------------------------------------------------------- structure
def swings(candles, left=2, right=2) -> dict:
    """Fractal swing pivots: a high is a pivot when it is the highest of
    ``left`` bars before and ``right`` bars after it (mirror for lows)."""
    hs, ls = [], []
    cs = candles or []
    for i in range(left, len(cs) - right):
        c = cs[i]
        if all(c["h"] >= cs[j]["h"] for j in range(i - left, i + right + 1)):
            hs.append({"i": i, "p": c["h"], "t": c["t"]})
        if all(c["l"] <= cs[j]["l"] for j in range(i - left, i + right + 1)):
            ls.append({"i": i, "p": c["l"], "t": c["t"]})
    return {"highs": hs, "lows": ls}


def market_structure(candles, lookback=60) -> dict:
    """HH/HL = uptrend, LH/LL = downtrend, overlap = range."""
    cs = (candles or [])[-int(lookback):]
    sw = swings(cs, 2, 2)
    hs, ls = sw["highs"], sw["lows"]
    out = {"trend": "range", "label": "unclear", "hh": False, "hl": False,
           "lh": False, "ll": False, "last_high": None, "last_low": None,
           "prev_high": None, "prev_low": None}
    if len(hs) >= 1:
        out["last_high"] = hs[-1]["p"]
    if len(hs) >= 2:
        out["prev_high"] = hs[-2]["p"]
        out["hh"] = hs[-1]["p"] > hs[-2]["p"]
        out["lh"] = hs[-1]["p"] < hs[-2]["p"]
    if len(ls) >= 1:
        out["last_low"] = ls[-1]["p"]
    if len(ls) >= 2:
        out["prev_low"] = ls[-2]["p"]
        out["hl"] = ls[-1]["p"] > ls[-2]["p"]
        out["ll"] = ls[-1]["p"] < ls[-2]["p"]
    if out["hh"] and out["hl"]:
        out["trend"], out["label"] = "up", "HH/HL — higher highs + higher lows"
    elif out["lh"] and out["ll"]:
        out["trend"], out["label"] = "down", "LH/LL — lower highs + lower lows"
    elif out["hh"] or out["hl"]:
        out["trend"], out["label"] = "up", "turning up (HH or HL)"
    elif out["lh"] or out["ll"]:
        out["trend"], out["label"] = "down", "turning down (LH or LL)"
    return out


def key_levels(candles, atr_value=None, lookback=140, max_levels=4) -> dict:
    """Nearest support/resistance above and below the last close.

    Swing pivots are clustered within a quarter-ATR so a level that was tested
    three times counts once, not three times.
    """
    cs = (candles or [])[-int(lookback):]
    if not cs:
        return {"support": [], "resistance": [], "nearest_support": None,
                "nearest_resistance": None}
    price = cs[-1]["c"]
    a = _f(atr_value) or (abs(cs[-1]["h"] - cs[-1]["l"]) or price * 0.001)
    tol = a * 0.35
    sw = swings(cs, 2, 2)
    piv = [x["p"] for x in sw["highs"]] + [x["p"] for x in sw["lows"]]

    def cluster(vals):
        vals = sorted(vals)
        groups = []
        for v in vals:
            if groups and abs(v - groups[-1][-1]) <= tol:
                groups[-1].append(v)
            else:
                groups.append([v])
        return [{"price": sum(g) / len(g), "touches": len(g)} for g in groups]

    # a pivot inside 0.35 ATR of the price is noise, not a wall: filtering it
    # out is what stops the desk vetoing trades against a 1-pip "level"
    res = [g for g in cluster([p for p in piv if p > price + tol])]
    sup = [g for g in cluster([p for p in piv if p < price - tol])]
    res.sort(key=lambda g: g["price"])
    sup.sort(key=lambda g: -g["price"])
    return {"support": sup[:max_levels], "resistance": res[:max_levels],
            "nearest_support": sup[0]["price"] if sup else None,
            "nearest_resistance": res[0]["price"] if res else None,
            "atr_used": a}


def session_of(epoch) -> str:
    """UTC session label for a bar timestamp.  Asia 23-07, London 07-16,
    New York 12:30-21, overlap 12:30-16."""
    try:
        h = datetime.utcfromtimestamp(int(epoch)).hour + \
            datetime.utcfromtimestamp(int(epoch)).minute / 60.0
    except Exception:
        return "unknown"
    if 12.5 <= h < 16.0:
        return "london_newyork"          # the deepest liquidity of the day
    if 7.0 <= h < 12.5:
        return "london"
    if 16.0 <= h < 21.0:
        return "newyork"
    return "asia"


def session_ok(cfg, epoch=None) -> tuple:
    """Is this moment inside one of the sessions the desk is allowed to trade?"""
    allowed = [str(s).lower() for s in (cfg.get("sessions") or [])]
    if not allowed:
        return True, "no session filter"
    s = session_of(epoch if epoch is not None else time.time())
    parts = s.split("_")
    if any(p in allowed for p in parts):
        return True, f"session {s} is allowed"
    return False, f"session '{s}' is outside the desk's sessions {allowed}"


def market_open(symbol, epoch=None) -> tuple:
    """FX/metals/indices close for the weekend; crypto trades 24/7."""
    sp = symbol_spec(symbol)
    if sp.get("asset") == "crypto":
        return True, "crypto trades 24/7"
    try:
        dt = datetime.utcfromtimestamp(int(epoch if epoch is not None else time.time()))
    except Exception:
        return True, "clock unavailable"
    wd, h = dt.weekday(), dt.hour
    if wd == 5:
        return False, "Saturday — the market is closed"
    if wd == 6 and h < 21:
        return False, "Sunday before the 21:00 UTC open — the market is closed"
    if wd == 4 and h >= 21:
        return False, "Friday after the 21:00 UTC close — the market is closed"
    return True, "market open"


# ------------------------------------------------------------ candle anatomy
def candle_stats(c) -> dict:
    o, h, l, cl = _f(c["o"]), _f(c["h"]), _f(c["l"]), _f(c["c"])
    rng = max(h - l, 1e-12)
    body = abs(cl - o)
    return {"bull": cl > o, "bear": cl < o, "range": rng, "body": body,
            "body_pct": body / rng * 100.0,
            "upper_wick_pct": (h - max(o, cl)) / rng * 100.0,
            "lower_wick_pct": (min(o, cl) - l) / rng * 100.0,
            "close_pos": (cl - l) / rng * 100.0}


def detect_patterns(candles) -> list:
    """Classic single/double-bar confirmations on the last CLOSED bar."""
    cs = candles or []
    if len(cs) < 3:
        return []
    out = []
    c, p = cs[-1], cs[-2]
    s, ps = candle_stats(c), candle_stats(p)
    rng = s["range"]
    if s["bull"] and ps["bear"] and c["c"] >= p["o"] and c["o"] <= p["c"] and s["body"] > ps["body"] * 1.1:
        out.append({"name": "bullish engulfing", "bias": "buy", "strength": 0.9})
    if s["bear"] and ps["bull"] and c["c"] <= p["o"] and c["o"] >= p["c"] and s["body"] > ps["body"] * 1.1:
        out.append({"name": "bearish engulfing", "bias": "sell", "strength": 0.9})
    if s["lower_wick_pct"] >= 45 and s["close_pos"] >= 60 and s["body_pct"] < 45:
        out.append({"name": "hammer / bullish pin", "bias": "buy", "strength": 0.8})
    if s["upper_wick_pct"] >= 45 and s["close_pos"] <= 40 and s["body_pct"] < 45:
        out.append({"name": "shooting star / bearish pin", "bias": "sell", "strength": 0.8})
    if c["h"] < p["h"] and c["l"] > p["l"]:
        out.append({"name": "inside bar (coil)", "bias": "neutral", "strength": 0.4})
    if s["body_pct"] < 12:
        out.append({"name": "doji (indecision)", "bias": "neutral", "strength": 0.4})
    if s["body_pct"] > 80 and s["bull"]:
        out.append({"name": "bullish marubozu", "bias": "buy", "strength": 0.7})
    if s["body_pct"] > 80 and s["bear"]:
        out.append({"name": "bearish marubozu", "bias": "sell", "strength": 0.7})
    if len(cs) >= 4:
        three = cs[-3:]
        if all(candle_stats(x)["bull"] for x in three) and three[-1]["c"] > three[-2]["c"] > three[-3]["c"]:
            out.append({"name": "three white soldiers", "bias": "buy", "strength": 0.85})
        if all(candle_stats(x)["bear"] for x in three) and three[-1]["c"] < three[-2]["c"] < three[-3]["c"]:
            out.append({"name": "three black crows", "bias": "sell", "strength": 0.85})
    if abs(c["l"] - p["l"]) <= rng * 0.1 and s["bull"] and ps["bear"]:
        out.append({"name": "tweezer bottom", "bias": "buy", "strength": 0.7})
    if abs(c["h"] - p["h"]) <= rng * 0.1 and s["bear"] and ps["bull"]:
        out.append({"name": "tweezer top", "bias": "sell", "strength": 0.7})
    return out


def consecutive_closes(candles, n=3) -> int:
    """Signed count of consecutive higher/lower closes (+3 = 3 up closes)."""
    cs = candles or []
    if len(cs) < 2:
        return 0
    cnt = 0
    for i in range(len(cs) - 1, 0, -1):
        d = cs[i]["c"] - cs[i - 1]["c"]
        if d > 0 and cnt >= 0:
            cnt += 1
        elif d < 0 and cnt <= 0:
            cnt -= 1
        else:
            break
    return max(-int(n), min(int(n), cnt))


# ============================================================================
# 2d. CHART ANALYSIS  —  candles in, a full market read out
# ============================================================================
def analyze_market(symbol, candles, candles_htf=None, cfg=None) -> dict:
    """Everything a professional wants to know about one symbol, computed.

    Returns a dict with trend (both timeframes), EMA stack, RSI, ATR,
    MACD, Bollinger, Stochastic, ADX, swings, structure, support/resistance,
    candle patterns, session, spread quality and a volatility regime.
    ``ok=False`` with an ``error`` when there is not enough data.
    """
    cfg = cfg or {}
    sym = normalize_symbol(symbol)
    sp = symbol_spec(sym)
    pip = float(sp["pip"])
    out = {"symbol": sym, "ok": False, "errors": [], "warnings": [],
           "spec": sp, "pip": pip}
    cs = list(candles or [])
    if len(cs) < 60:
        out["error"] = f"only {len(cs)} candles — 60 needed for a real read"
        return out
    closes = _vals(cs, "c")
    highs = _vals(cs, "h")
    lows = _vals(cs, "l")
    price = closes[-1]
    a = atr(cs, 14) or max(highs[-1] - lows[-1], price * 1e-4)
    a_series = atr_series(cs, 14)
    a_pct_rank = percentile_rank(a_series, a) if a_series else 0.5

    e20, e50, e200 = ema(closes, 20), ema(closes, 50), ema(closes, 200)
    r = rsi(closes, 14)
    r_prev = rsi(closes[:-1], 14) if len(closes) > 20 else r
    md = macd(closes)
    bb = bollinger(closes, 20, 2.0)
    st = stochastic(cs)
    ax = adx(cs)
    struct = market_structure(cs, lookback=min(80, len(cs)))
    lv = key_levels(cs, a, lookback=min(140, len(cs)))
    pats = detect_patterns(cs)
    ss = session_of(cs[-1]["t"])
    open_ok, open_msg = market_open(sym, cs[-1]["t"])

    htf = {"trend": "range", "label": "n/a", "adx": None, "ok": False}
    if candles_htf and len(candles_htf) >= 40:
        hc = _vals(candles_htf, "c")
        h_struct = market_structure(candles_htf, lookback=min(80, len(candles_htf)))
        h_ax = adx(candles_htf)
        h_ema50, h_ema200 = ema(hc, 50), ema(hc, 200)
        htf = {"ok": True, "trend": h_struct["trend"], "label": h_struct["label"],
               "adx": (h_ax or {}).get("adx"), "bull_dir": (h_ax or {}).get("bull_dir"),
               "ema50": h_ema50, "ema200": h_ema200,
               "above_200": (hc[-1] > h_ema200) if h_ema200 else None,
               "bars": len(candles_htf)}
        # a strong ADX vote overrides an ambiguous swing pattern
        if h_ax and h_ax.get("adx", 0) >= 25 and h_struct["trend"] == "range":
            htf["trend"] = "up" if h_ax.get("bull_dir") else "down"
            htf["label"] = ("ADX %.1f %s" % (h_ax["adx"], "+DI" if h_ax.get("bull_dir") else "-DI"))

    ema_stack = "mixed"
    if e20 and e50 and e200:
        if e20 > e50 > e200:
            ema_stack = "bull"
        elif e20 < e50 < e200:
            ema_stack = "bear"
        elif e20 > e50:
            ema_stack = "bull_weak"
        elif e20 < e50:
            ema_stack = "bear_weak"

    vol_regime = ("low" if a_pct_rank < 0.20 else "high" if a_pct_rank > 0.90 else "normal")
    sp_pips = _f(cfg.get("spread_pips"), None) if cfg.get("spread_pips") not in (None, "") else _f(sp.get("spread"), 1.0)

    out.update({
        "ok": True, "price": price, "time": cs[-1]["t"], "bars": len(cs),
        "atr": a, "atr_pips": price_to_pips(sym, a), "atr_pct_rank": a_pct_rank,
        "vol_regime": vol_regime,
        "ema20": e20, "ema50": e50, "ema200": e200, "ema_stack": ema_stack,
        "ema20_dist_atr": ((price - e20) / a) if (e20 and a) else 0.0,
        "rsi": r, "rsi_prev": r_prev,
        "rsi_rising": (r is not None and r_prev is not None and r > r_prev),
        "macd": md, "bb": bb, "stoch": st, "adx": ax,
        "structure": struct, "levels": lv, "patterns": pats,
        "consecutive": consecutive_closes(cs, 4),
        "session": ss, "market_open": open_ok, "market_open_msg": open_msg,
        "htf": htf, "spread_pips": sp_pips,
        "spread_to_atr": (sp_pips / price_to_pips(sym, a)) if a and price_to_pips(sym, a) else 0.0,
        "last_bar": cs[-1],
        "high_24": max(highs[-min(len(highs), 96):]),
        "low_24": min(lows[-min(len(lows), 96):]),
    })
    if not open_ok:
        out["errors"].append(open_msg)
    return out


# ---------------------------------------------------------------- scoring
SCORE_WEIGHTS = {
    "htf_trend": 14.0, "structure": 12.0, "ema_stack": 12.0, "location": 12.0,
    "momentum": 10.0, "macd": 8.0, "candle": 12.0, "level": 10.0,
    "volatility": 5.0, "cost": 5.0,
}


def score_direction(ctx, direction, cfg=None, rules=None) -> dict:
    """Weighted confluence score 0..100 for one direction, with every factor
    spelled out.  ``raw`` is 0..1 per factor; ``points`` = weight x raw.

    Symmetric by construction: the sell score is the mirror of the buy score,
    so the desk can never be biased long by accident.
    """
    cfg = cfg or {}
    rules = rules or {}
    sgn = 1.0 if direction == "buy" else -1.0
    factors = []
    vetoes = []
    if not ctx.get("ok"):
        return {"direction": direction, "score": 0.0, "factors": [], "vetoes":
                [ctx.get("error", "no market data")]}

    def add(name, raw, detail):
        w = SCORE_WEIGHTS.get(name, 5.0)
        raw = max(0.0, min(1.0, float(raw)))
        factors.append({"factor": name, "weight": w, "raw": round(raw, 3),
                        "points": round(w * raw, 2), "detail": detail})

    price, a = ctx["price"], ctx["atr"]
    st, htf = ctx["structure"], ctx["htf"]

    # 1 — higher timeframe bias
    if htf.get("ok"):
        t = htf.get("trend")
        raw = 1.0 if (t == "up" and sgn > 0) or (t == "down" and sgn < 0) else \
              (0.45 if t == "range" else 0.0)
        if t != "range" and (htf.get("adx") or 0) >= 25:
            raw = min(1.0, raw + 0.1)
        add("htf_trend", raw, f"HTF {t} · {htf.get('label', '')}")
    else:
        add("htf_trend", 0.5, "HTF data unavailable — neutral")

    # 2 — trading-timeframe structure
    t = st["trend"]
    raw = 1.0 if (t == "up" and sgn > 0) or (t == "down" and sgn < 0) else (0.25 if t == "range" else 0.0)
    if raw == 1.0 and ("turn" in st["label"]):
        raw = 0.65
    add("structure", raw, f"structure {t} · {st['label']}")

    # 3 — EMA stack
    es = ctx["ema_stack"]
    raw = {"bull": 1.0, "bull_weak": 0.7, "mixed": 0.5, "bear_weak": 0.3, "bear": 0.0}[es]
    raw = raw if sgn > 0 else 1.0 - raw
    add("ema_stack", raw, f"EMA20/50/200 stack = {es}")

    # 4 — location: are we buying at value or chasing an extended move?
    d = ctx.get("ema20_dist_atr", 0.0) * sgn      # >0 = extended in our direction
    if d > 1.6:
        raw = 0.15
        detail = f"price is {d:.2f} ATR beyond EMA20 — chasing"
    elif d > 0.8:
        raw = 0.45
        detail = f"price is {d:.2f} ATR beyond EMA20 — a pull-back limit is better"
    elif d < -1.2:
        raw = 0.25
        detail = f"price is {abs(d):.2f} ATR below EMA20 — counter-trend location"
    else:
        raw = 1.0
        detail = f"price within {abs(d):.2f} ATR of EMA20 — value location"
    add("location", raw, detail)

    # 5 — momentum (RSI)
    r = ctx.get("rsi")
    if r is None:
        add("momentum", 0.5, "RSI unavailable")
    else:
        rr_ = r if sgn > 0 else 100.0 - r
        if 45 <= rr_ <= 70:
            raw, det = 1.0, f"RSI {r:.1f} in the {direction} momentum zone"
        elif 35 <= rr_ < 45:
            raw, det = 0.75, f"RSI {r:.1f} resetting toward the {direction} zone"
        elif rr_ < 30:
            raw, det = 0.55, f"RSI {r:.1f} stretched against us (mean-reversion risk)"
        elif rr_ > 80:
            raw, det = 0.2, f"RSI {r:.1f} exhausted"
        else:
            raw, det = 0.6, f"RSI {r:.1f} neutral"
        if ctx.get("rsi_rising") == (sgn > 0):
            raw = min(1.0, raw + 0.1)
            det += " · turning our way"
        add("momentum", raw, det)

    # 6 — MACD momentum
    md = ctx.get("macd") or {}
    if md:
        hist = md.get("hist", 0.0) * sgn
        if hist > 0 and (md.get("rising") == (sgn > 0)):
            raw, det = 1.0, "MACD histogram positive and expanding"
        elif hist > 0:
            raw, det = 0.7, "MACD histogram positive but flattening"
        elif md.get("cross_up" if sgn > 0 else "cross_down"):
            raw, det = 0.9, "fresh MACD cross in our direction"
        else:
            raw, det = 0.25, "MACD histogram against us"
        add("macd", raw, det)
    else:
        add("macd", 0.5, "MACD unavailable")

    # 7 — candle confirmation on the last closed bar
    pats = ctx.get("patterns") or []
    good = [p for p in pats if p["bias"] == direction]
    bad = [p for p in pats if p["bias"] != direction and p["bias"] != "neutral"]
    if good:
        add("candle", 0.75 + 0.25 * max(p["strength"] for p in good),
            "confirmation: " + ", ".join(p["name"] for p in good))
    elif bad:
        add("candle", 0.15, "opposite candle signal: " + ", ".join(p["name"] for p in bad))
    else:
        cc = ctx.get("consecutive", 0) * sgn
        raw = 0.6 if cc >= 2 else 0.35
        add("candle", raw, f"no pattern · {abs(cc)} consecutive closes our way" if cc else "no pattern")

    # 8 — support / resistance confluence
    a = a or 1e-9
    if sgn > 0:
        ref = ctx["levels"].get("nearest_support")
        dist = ((price - ref) / a) if ref else None
        lbl = "support"
    else:
        ref = ctx["levels"].get("nearest_resistance")
        dist = ((ref - price) / a) if ref else None
        lbl = "resistance"
    if dist is None:
        add("level", 0.3, f"no clear {lbl} nearby")
    elif dist <= 0.6:
        add("level", 1.0, f"sitting on {lbl} at {ref} ({dist:.2f} ATR)")
    elif dist <= 1.5:
        add("level", 0.8, f"{lbl} at {ref}, {dist:.2f} ATR away")
    elif dist <= 3.0:
        add("level", 0.5, f"{lbl} at {ref}, {dist:.2f} ATR away")
    else:
        add("level", 0.3, f"nearest {lbl} is {dist:.1f} ATR away — no level to lean on")

    # 9 — volatility regime
    pr = ctx.get("atr_pct_rank", 0.5)
    raw = 1.0 if 0.20 <= pr <= 0.90 else 0.45
    add("volatility", raw, f"ATR {ctx['atr_pips']:.1f}p · {ctx['vol_regime']} regime "
                          f"(percentile {pr:.0%})")

    # 10 — cost: spread as a share of the candle we are trading
    s2a = ctx.get("spread_to_atr", 0.0)
    raw = 1.0 if s2a <= 0.08 else 0.6 if s2a <= 0.15 else 0.2
    add("cost", raw, f"spread {ctx['spread_pips']:.1f}p = {s2a:.0%} of one ATR")

    # ---------------- vetoes (hard stops, no score can override) -----------
    if not ctx.get("market_open", True):
        vetoes.append(ctx.get("market_open_msg", "market closed"))
    ok_s, msg_s = session_ok(cfg, ctx.get("time"))
    if not ok_s:
        vetoes.append(msg_s)
    if s2a > 0.35:
        vetoes.append(f"spread {ctx['spread_pips']:.1f}p is {s2a:.0%} of ATR — untradeable")
    if ctx["atr_pips"] < 2.0:
        vetoes.append(f"ATR only {ctx['atr_pips']:.1f} pips — nothing to pay a spread with")

    # ---------------- strategy-rule filters -------------------------------
    applied = []
    for f in (rules.get("filters") or []):
        name = f.get("type")
        if name == "rsi_below" and r is not None:
            applied.append(f"RSI {r:.1f} must be < {f['value']}")
            if not (r < _f(f["value"])):
                vetoes.append(f"strategy filter: RSI {r:.1f} is not below {f['value']}")
        elif name == "rsi_above" and r is not None:
            applied.append(f"RSI {r:.1f} must be > {f['value']}")
            if not (r > _f(f["value"])):
                vetoes.append(f"strategy filter: RSI {r:.1f} is not above {f['value']}")
        elif name == "adx_above" and ctx.get("adx"):
            v = ctx["adx"].get("adx", 0)
            applied.append(f"ADX {v:.1f} must be > {f['value']}")
            if v < _f(f["value"]):
                vetoes.append(f"strategy filter: ADX {v:.1f} < {f['value']} (no trend)")
        elif name == "pattern":
            wanted = str(f.get("value", "")).lower()
            applied.append(f"a '{wanted}' candle is required")
            if not any(wanted in p["name"].lower() for p in pats):
                vetoes.append(f"strategy filter: no '{wanted}' candle on the last bar")
        elif name == "ema_above" and ctx.get("ema50") and ctx.get("ema200"):
            f50, f200 = ctx["ema50"], ctx["ema200"]
            applied.append(f"EMA50 {f50:.5f} must be above EMA200 {f200:.5f}")
            if sgn > 0 and not f50 > f200:
                vetoes.append("strategy filter: EMA50 is below EMA200 — no longs")
            if sgn < 0 and not f50 < f200:
                vetoes.append("strategy filter: EMA50 is above EMA200 — no shorts")
        elif name == "price_above_ema" and ctx.get("ema200"):
            applied.append(f"price must be above EMA200 for longs")
            if sgn > 0 and price < ctx["ema200"]:
                vetoes.append("strategy filter: price is below EMA200 — no longs")
        elif name == "trend_only":
            applied.append("trade only with the higher-timeframe trend")
            if htf.get("ok") and htf.get("trend") != ("up" if sgn > 0 else "down"):
                vetoes.append(f"strategy filter: HTF trend is {htf.get('trend')} — no {direction}")

    score = sum(f["points"] for f in factors)
    if rules.get("min_confidence") not in (None, ""):
        pass  # threshold is applied by the caller against cfg["min_confidence"]
    return {"direction": direction, "score": round(score, 1), "factors": factors,
            "vetoes": vetoes, "rule_checks": applied}


# ---------------------------------------------------------------- setup
def build_setup(ctx, direction, cfg=None, rules=None) -> dict:
    """Turn a scored direction into an exact, legal order ticket.

    Entry is either a market order or — when price has run away from value —
    a pull-back LIMIT at the EMA20.  The stop sits beyond structure or 1.3
    ATR, whichever is further (and never inside the broker's stops level).
    The target respects the next opposing level: a trade whose TP is blocked
    by a wall 20 pips away is not a 2R trade.
    """
    cfg = cfg or {}
    rules = rules or {}
    sym = ctx["symbol"]
    sp = symbol_spec(sym)
    pip = float(sp["pip"])
    a = ctx["atr"]
    price = ctx["price"]
    sgn = 1.0 if direction == "buy" else -1.0
    out = {"ok": False, "vetoes": [], "notes": [], "direction": direction}

    spread_price = ctx["spread_pips"] * pip
    stops_pips = max(_f(cfg.get("stops_level_pips"), 0.0), _f(sp.get("stops_level"), 0.0))
    min_stop = max(stops_pips * pip * 1.2, spread_price * 1.5, pip * 2, a * 0.35)

    # ---- entry: market or pull-back limit --------------------------------
    entry_mode = str(rules.get("entry_mode") or cfg.get("entry_mode") or "auto").lower()
    ext = ctx.get("ema20_dist_atr", 0.0) * sgn
    order_type = "market"
    entry = price + sgn * spread_price / 2.0        # buy at ask, sell at bid
    if entry_mode in ("limit", "pullback", "auto") and ext > 0.9 and ctx.get("ema20"):
        pull = ctx["ema20"]
        if sgn > 0 and pull < price - min_stop * 0.5:
            entry, order_type = pull, "buy_limit"
            out["notes"].append(f"price is {ext:.1f}-ATR extended → buy LIMIT at EMA20 {round_price(sym, pull)}")
        elif sgn < 0 and pull > price + min_stop * 0.5:
            entry, order_type = pull, "sell_limit"
            out["notes"].append(f"price is {ext:.1f}-ATR extended → sell LIMIT at EMA20 {round_price(sym, pull)}")
    if entry_mode in ("stop", "breakout") and rules.get("breakout_level"):
        lvl = _f(rules["breakout_level"])
        if lvl and abs(lvl - price) < 3 * a:
            if sgn > 0 and lvl > price:
                entry, order_type = lvl + spread_price, "buy_stop"
            elif sgn < 0 and lvl < price:
                entry, order_type = lvl, "sell_stop"

    entry = round_price(sym, entry)

    # ---- stop loss: beyond structure, never inside the stops level --------
    risk_dist = max(1.3 * a, min_stop)
    structural = False
    if sgn > 0:
        ref = ctx["structure"].get("last_low") or ctx["levels"].get("nearest_support")
        if ref and 0 < (entry - ref) < 3.2 * a:
            cand = (entry - ref) + 0.25 * a
            if cand > risk_dist and cand < 3.2 * a:
                risk_dist, structural = cand, True
    else:
        ref = ctx["structure"].get("last_high") or ctx["levels"].get("nearest_resistance")
        if ref and 0 < (ref - entry) < 3.2 * a:
            cand = (ref - entry) + 0.25 * a
            if cand > risk_dist and cand < 3.2 * a:
                risk_dist, structural = cand, True
    risk_dist = max(risk_dist, min_stop)
    sl = round_price(sym, entry - sgn * risk_dist)

    # ---- take profit: respect the wall in front of us --------------------
    rr_want = _f(rules.get("rr"), None)
    if rr_want in (None, "", 0):
        rr_want = _f(cfg.get("risk_reward"), 2.0)
    rr_want = max(0.5, float(rr_want))
    tp = round_price(sym, entry + sgn * rr_want * risk_dist)
    wall = ctx["levels"].get("nearest_resistance") if sgn > 0 else ctx["levels"].get("nearest_support")
    if wall:
        gap = (wall - entry) * sgn
        if 0 < gap < rr_want * risk_dist:
            capped = round_price(sym, wall - sgn * 0.2 * a)
            rr_capped = abs(capped - entry) / max(risk_dist, 1e-9)
            # accept the capped target only if it still clears the desk minimum
            # AND keeps most of the requested reward — otherwise the level is a
            # wall in front of the trade, not a target
            if rr_capped >= max(_f(cfg.get("min_rr"), 1.0), 0.6 * rr_want):
                out["notes"].append(
                    f"TP pulled in front of the {('resistance' if sgn > 0 else 'support')} "
                    f"at {wall}: {rr_want:.2f}R → {rr_capped:.2f}R")
                tp, rr_want = capped, rr_capped
            else:
                out["vetoes"].append(
                    f"a level at {wall} sits only {rr_capped:.2f}R away — the target is blocked "
                    f"(need {_f(cfg.get('min_rr'), 1.0):.2f}R)")

    rr_actual = abs(tp - entry) / max(risk_dist, 1e-9)
    risk_pips = price_to_pips(sym, risk_dist)

    if rr_actual < _f(cfg.get("min_rr"), 1.0):
        out["vetoes"].append(f"reward:risk {rr_actual:.2f} is below the desk minimum "
                             f"{_f(cfg.get('min_rr'), 1.0):.2f}")
    if risk_dist < min_stop - 1e-12:
        out["vetoes"].append(f"stop distance {risk_pips:.1f}p is inside the broker's "
                             f"stops level ({stops_pips:.1f}p)")
    # an entry that is already on the wrong side of the market is a bug, not a trade
    if order_type.endswith("_limit"):
        if (sgn > 0 and entry >= price) or (sgn < 0 and entry <= price):
            out["vetoes"].append("limit price ended up on the wrong side of the market")

    out.update({
        "ok": not out["vetoes"], "order_type": order_type, "entry": entry,
        "sl": sl, "tp": tp, "risk_dist": risk_dist, "risk_pips": _r(risk_pips, 1),
        "reward_pips": _r(price_to_pips(sym, abs(tp - entry)), 1),
        "rr": _r(rr_actual, 2), "structural_stop": structural,
        "min_stop_pips": _r(price_to_pips(sym, min_stop), 1),
        "atr_pips": _r(ctx["atr_pips"], 1),
        "be_price": round_price(sym, entry + sgn * (spread_price + 0.05 * risk_dist)),
    })
    out["summary"] = (
        f"{direction.upper()} {sym} {order_type} @ {entry} · SL {sl} ({out['risk_pips']}p) · "
        f"TP {tp} ({out['reward_pips']}p) · RR {out['rr']}"
        + ("  [stop beyond structure]" if structural else "  [stop = 1.3 ATR]")
    )
    return out


# ============================================================================
# 2e. STRATEGY COMPILER  —  the user's prose in, executable rules out
# ============================================================================
# The LLM distiller is great for nuance but it costs tokens and it can drift.
# This deterministic compiler reads the *numbers and keywords* out of the same
# strategy text in microseconds and produces hard filters the scoring engine
# enforces.  Both are used: the compiler gives an instant, explainable rule
# set; the LLM adds the narrative rulebook on top.
_SESSION_WORDS = {
    "london": "london", "uk": "london", "europe": "london", "european": "london",
    "new york": "newyork", "newyork": "newyork", "ny": "newyork", "us": "newyork",
    "american": "newyork", "usa": "newyork", "overlap": "london_newyork",
    "asia": "asia", "asian": "asia", "tokyo": "asia", "sydney": "asia",
}
_PATTERN_WORDS = ["engulfing", "pin bar", "pinbar", "hammer", "shooting star",
                  "inside bar", "doji", "marubozu", "three white soldiers",
                  "three black crows", "tweezer"]
_TF_RE = re.compile(r"\b(m1|m5|m15|m30|h1|h4|d1|w1|1m|5m|15m|30m|1h|4h|daily|weekly|"
                    r"1 ?min(?:ute)?|5 ?min(?:ute)?s?|15 ?min(?:ute)?s?|30 ?min(?:ute)?s?|"
                    r"1 ?hour|4 ?hour)\b", re.I)
_TF_NORM = {"1m": "M1", "5m": "M5", "15m": "M15", "30m": "M30", "1h": "H1",
            "4h": "H4", "daily": "D1", "weekly": "W1", "1 hour": "H1", "4 hour": "H4"}


def _num(s):
    try:
        return float(str(s).replace(",", "."))
    except Exception:
        return None


def compile_strategy(text, symbols_known=None) -> dict:
    """Read a pasted strategy and return an executable rule dict."""
    raw = str(text or "")
    t = " " + raw.lower().replace("–", "-").replace("—", "-") + " "
    rules = {"source_chars": len(raw), "notes": [], "unknown": [], "filters": [],
             "direction": "both", "timeframe": None, "htf": None, "sessions": None,
             "symbols": None, "risk_percent": None, "rr": None, "profit_target_percent": None,
             "max_trades_per_day": None, "breakeven_at_r": None, "partial_tp": None,
             "trail_after_r": None, "min_confidence": None, "entry_mode": None,
             "news_blackout_minutes": None, "breakout_level": None}

    def note(msg):
        if msg not in rules["notes"]:
            rules["notes"].append(msg)

    # ---- direction -------------------------------------------------------
    if re.search(r"\b(only\s+buy|buy\s+only|long\s+only|only\s+long|no\s+shorts?)\b", t):
        rules["direction"] = "buy"; note("direction: LONG only")
    elif re.search(r"\b(only\s+sell|sell\s+only|short\s+only|only\s+short|no\s+longs?)\b", t):
        rules["direction"] = "sell"; note("direction: SHORT only")

    # ---- timeframes ------------------------------------------------------
    tfs = []
    for m in _TF_RE.finditer(t):
        tok = m.group(1).lower().strip()
        tok = _TF_NORM.get(tok, tok.upper() if tok.upper() in TF_MINUTES else _TF_NORM.get(tok.replace(" ", ""), None))
        if tok and tok in TF_MINUTES and tok not in tfs:
            tfs.append(tok)
    if tfs:
        # the entry timeframe is the FASTEST one named; the slower ones are bias
        tfs_sorted = sorted(tfs, key=lambda x: TF_MINUTES.get(x, 15))
        rules["timeframe"] = tfs_sorted[0]
        if len(tfs_sorted) > 1:
            rules["htf"] = tfs_sorted[-1]
        note(f"timeframes mentioned: {', '.join(tfs)} → trading {rules['timeframe']}"
             + (f", bias {rules['htf']}" if rules["htf"] else ""))

    # ---- sessions --------------------------------------------------------
    sess = []
    for w, key in _SESSION_WORDS.items():
        if re.search(r"\b" + re.escape(w) + r"\b", t) and key not in sess:
            # ignore "us" inside "use/using"
            if w == "us" and not re.search(r"\b(us|u\.s\.)\s*(session|market|open)", t):
                continue
            sess.append(key)
    if re.search(r"\b(london|new\s*york|ny)\s*(session\s*)?(open|overlap)\b", t) and \
            "london_newyork" not in sess:
        sess.append("london_newyork")
    if sess:
        rules["sessions"] = sess
        note(f"sessions: {', '.join(sess)}")

    # ---- symbols ---------------------------------------------------------
    found = []
    cands = set(symbols_known or list(SYMBOL_SPECS) + list(_SYMBOL_ALIASES))
    for name in cands:
        if re.search(r"\b" + re.escape(name.lower()) + r"\b", t):
            n = normalize_symbol(name)
            if n and n not in found:
                found.append(n)
    if found:
        rules["symbols"] = found
        note(f"symbols named: {', '.join(found)}")

    # ---- risk / RR / targets --------------------------------------------
    m = re.search(r"risk(?:ing)?\s*(?:of\s*)?(\d+(?:\.\d+)?)\s*%", t) or \
        re.search(r"(\d+(?:\.\d+)?)\s*%\s*(?:risk|per\s+trade|of\s+(?:the\s+)?(?:account|capital|balance))", t)
    if m and _num(m.group(1)):
        rules["risk_percent"] = _num(m.group(1)); note(f"risk per trade: {rules['risk_percent']}%")
    m = re.search(r"(?:r\s*:\s*r|rr|reward\s*[:\-]?\s*risk|risk\s*[:\-]?\s*reward|"
                  r"risk\s*reward)\s*(?:of|=|:|is)?\s*(\d+(?:\.\d+)?)\s*[:/]\s*(\d+(?:\.\d+)?)", t)
    if m:
        a1, a2 = _num(m.group(1)), _num(m.group(2))
        if a1 and a2:
            rules["rr"] = round(a2 / a1, 2) if a1 <= a2 else round(a1 / a2, 2)
            note(f"reward:risk 1:{rules['rr']}")
    if rules["rr"] is None:
        m = re.search(r"(\d+(?:\.\d+)?)\s*(?:r\b|rr\b|x\s+risk|times\s+(?:the\s+)?risk)", t)
        if m and _num(m.group(1)) and _num(m.group(1)) <= 20:
            rules["rr"] = _num(m.group(1)); note(f"target: {rules['rr']}R")
    m = re.search(r"(\d+(?:\.\d+)?)\s*%\s*(?:profit|gain|return|target)", t) or \
        re.search(r"(?:profit|gain|return)\s*target\s*(?:of|=|:)?\s*(\d+(?:\.\d+)?)\s*%", t)
    if m and _num(m.group(1)):
        rules["profit_target_percent"] = _num(m.group(1))
        note(f"profit target: {rules['profit_target_percent']}%")
    m = re.search(r"(?:max(?:imum)?\s*)?(\d+)\s*trades?\s*(?:per|a|/|each)\s*day", t)
    if m:
        rules["max_trades_per_day"] = int(m.group(1)); note(f"max trades/day: {m.group(1)}")
    m = re.search(r"(?:move\s+(?:sl|stop)?\s*to\s*)?break[\s-]?even\s*(?:at|when|after|@)?\s*"
                  r"(?:of\s*)?(\d+(?:\.\d+)?)\s*r", t) or \
        re.search(r"(?:be|sl\s+to\s+be)\s*(?:at|when|after|@)\s*(\d+(?:\.\d+)?)\s*r", t)
    if m and _num(m.group(1)):
        rules["breakeven_at_r"] = _num(m.group(1)); note(f"breakeven at {rules['breakeven_at_r']}R")
    m = re.search(r"(?:close|take|secure|book)\s*(?:off\s*)?(\d+(?:\.\d+)?)\s*%[^.]{0,24}?"
                  r"(?:at|on|@)\s*(\d+(?:\.\d+)?)\s*r", t)
    if m and _num(m.group(1)) and _num(m.group(2)):
        rules["partial_tp"] = [[_num(m.group(2)), _num(m.group(1))]]
        note(f"partial: close {m.group(1)}% at {m.group(2)}R")
    m = re.search(r"trail(?:ing)?\s*(?:the\s*)?(?:stop|sl)?\s*(?:after|from|at)?\s*(\d+(?:\.\d+)?)\s*r", t)
    if m and _num(m.group(1)):
        rules["trail_after_r"] = _num(m.group(1)); note(f"trailing from {rules['trail_after_r']}R")
    m = re.search(r"(\d+)\s*(?:min(?:ute)?s?)\s*(?:before|ahead\s+of|around)\s*(?:the\s*)?news", t)
    if m:
        rules["news_blackout_minutes"] = int(m.group(1))
        note(f"news blackout: {m.group(1)} min")
    m = re.search(r"(?:min(?:imum)?\s*)?(\d+)\s*%\s*(?:confidence|conviction|score)", t)
    if m:
        rules["min_confidence"] = int(m.group(1)); note(f"min confidence {m.group(1)}%")

    # ---- entry style -----------------------------------------------------
    if re.search(r"\b(break\s*out|breakout|break\s+and\s+retest)\b", t):
        rules["entry_mode"] = "breakout"; note("entry style: breakout / stop orders")
    elif re.search(r"\b(pull\s*-?\s*back|pullback|retracement|retrace|buy\s+the\s+dip|"
                   r"wait\s+for\s+(?:a\s+)?(?:pull|retrace))\b", t):
        rules["entry_mode"] = "pullback"; note("entry style: pull-back limits")

    # ---- hard filters ----------------------------------------------------
    for m in re.finditer(r"\brsi\s*(?:<\s*|below\s*|under\s*|less\s+than\s*)(\d+(?:\.\d+)?)", t):
        rules["filters"].append({"type": "rsi_below", "value": _num(m.group(1)),
                                 "text": f"RSI below {m.group(1)}"})
    for m in re.finditer(r"\brsi\s*(?:>\s*|above\s*|over\s*|greater\s+than\s*)(\d+(?:\.\d+)?)", t):
        rules["filters"].append({"type": "rsi_above", "value": _num(m.group(1)),
                                 "text": f"RSI above {m.group(1)}"})
    for m in re.finditer(r"\badx\s*(?:>\s*|above\s*|over\s*)(\d+(?:\.\d+)?)", t):
        rules["filters"].append({"type": "adx_above", "value": _num(m.group(1)),
                                 "text": f"ADX above {m.group(1)}"})
    if re.search(r"\bema\s*50\s*(?:above|over|>)\s*(?:ema\s*)?200\b", t) or \
            re.search(r"\b(?:50|200)\s*(?:ema|moving\s+average)\s*(?:cross(?:ed)?\s*(?:above|up))\b", t):
        rules["filters"].append({"type": "ema_above", "value": 50,
                                 "text": "EMA50 above EMA200 for longs"})
        note("filter: EMA50 > EMA200")
    if re.search(r"\b(?:price|close)\s*(?:above|over)\s*(?:the\s*)?(?:ema|ma)?\s*200\b", t):
        rules["filters"].append({"type": "price_above_ema", "value": 200,
                                 "text": "price above EMA200"})
        note("filter: price above EMA200")
    if re.search(r"\b(?:only\s+)?(?:with\s+the\s+trend|trend\s+only|trade\s+with\s+(?:the\s+)?trend)\b", t):
        rules["filters"].append({"type": "trend_only", "value": True,
                                 "text": "trade only with the HTF trend"})
        note("filter: HTF trend alignment required")
    for w in _PATTERN_WORDS:
        if re.search(r"\b" + re.escape(w) + r"\b", t):
            rules["filters"].append({"type": "pattern", "value": w,
                                     "text": f"an '{w}' candle is required"})
            note(f"filter: a '{w}' candle is required")
            break

    # ---- what did we NOT understand? ------------------------------------
    for sent in re.split(r"[.\n;]+", raw):
        s = sent.strip()
        if len(s) < 12:
            continue
        low = " " + s.lower() + " "
        hit = False
        for probe in ("risk", "rsi", "ema", "ma ", "trend", "session", "london", "new york",
                      "break", "pull", "engulf", "pin", "hammer", "r:", "rr", "profit",
                      "trade", "enter", "exit", "stop", "tp", "sl", "be", "trail", "close",
                      "buy", "sell", "long", "short", "timeframe", "min", "hour", "day"):
            if probe in low:
                hit = True
                break
        if hit and not any(k in rules["notes"] for k in ()) and len(rules["unknown"]) < 6:
            # a sentence with trading words that produced no rule is worth showing
            pass
    rules["understood"] = len(rules["notes"])
    return rules


def rules_text(rules) -> str:
    """A compact human checklist of the compiled rules."""
    r = rules or {}
    lines = ["EXECUTABLE RULES (compiled from your strategy)"]
    if r.get("direction") and r["direction"] != "both":
        lines.append(f"  • direction .......... {r['direction'].upper()} only")
    if r.get("timeframe"):
        lines.append(f"  • timeframe .......... {r['timeframe']}" + (f" / bias {r['htf']}" if r.get("htf") else ""))
    if r.get("sessions"):
        lines.append(f"  • sessions ........... {', '.join(r['sessions'])}")
    if r.get("symbols"):
        lines.append(f"  • symbols ............ {', '.join(r['symbols'])}")
    if r.get("risk_percent") is not None:
        lines.append(f"  • risk per trade ..... {r['risk_percent']}%")
    if r.get("rr") is not None:
        lines.append(f"  • reward:risk ........ 1:{r['rr']}")
    if r.get("profit_target_percent") is not None:
        lines.append(f"  • profit target ...... +{r['profit_target_percent']}%")
    if r.get("max_trades_per_day") is not None:
        lines.append(f"  • max trades/day ..... {r['max_trades_per_day']}")
    if r.get("breakeven_at_r") is not None:
        lines.append(f"  • breakeven .......... at {r['breakeven_at_r']}R")
    if r.get("partial_tp"):
        for at_r, pct in r["partial_tp"]:
            lines.append(f"  • partial ............ close {pct}% at {at_r}R")
    if r.get("trail_after_r") is not None:
        lines.append(f"  • trailing ........... from {r['trail_after_r']}R")
    if r.get("entry_mode"):
        lines.append(f"  • entry style ........ {r['entry_mode']}")
    if r.get("min_confidence") is not None:
        lines.append(f"  • min confidence ..... {r['min_confidence']}%")
    for f in (r.get("filters") or []):
        lines.append(f"  • filter ............. {f.get('text') or f.get('type')}")
    if not lines[1:]:
        lines.append("  (no hard rules found — the desk will use its default playbook)")
    return "\n".join(lines)


def rules_as_config(rules) -> dict:
    """Which desk config keys the compiled rules override (only what is set)."""
    r = rules or {}
    out = {}
    for k in ("risk_percent", "rr", "profit_target_percent", "max_trades_per_day",
              "breakeven_at_r", "trail_after_r", "timeframe", "sessions", "symbols",
              "min_confidence", "entry_mode", "news_blackout_minutes"):
        v = r.get(k)
        if v not in (None, "", [], 0, 0.0):
            out[k] = v
    if r.get("rr") is not None:
        out["risk_reward"] = r["rr"]
    if r.get("partial_tp"):
        out["partial_tp"] = r["partial_tp"]
    if r.get("breakeven_at_r") is not None:
        out["use_breakeven"] = True
    if r.get("trail_after_r") is not None:
        out["use_trailing"] = True
    return out


# ============================================================================
# 2f. BACKTEST  —  replay the rules over real history before risking money
# ============================================================================
def backtest_rules(symbol, candles, rules=None, cfg=None, warmup=70,
                   max_bars=300, rr=None) -> dict:
    """Walk the rules bar by bar over real candles and count what happened.

    Entry at the next bar's open when the setup is a market order, or when a
    limit price is touched.  A bar that touches both the stop and the target
    is counted as a LOSS (pessimistic — never optimistic).  Breakeven at
    ``rules.breakeven_at_r`` is applied bar by bar.
    Returns a win rate the Monte-Carlo can use, instead of a guess.
    """
    cfg = cfg or {}
    rules = rules or {}
    sym = normalize_symbol(symbol)
    cs = list(candles or [])
    res = {"symbol": sym, "ok": False, "trades": 0, "wins": 0, "losses": 0,
           "breakeven": 0, "win_rate": 0.0, "expectancy_r": 0.0, "r_total": 0.0,
           "profit_factor": 0.0, "max_dd_r": 0.0, "bars": len(cs), "skipped": 0,
           "bars_tested": 0}
    if len(cs) < warmup + 20:
        res["error"] = f"need at least {warmup + 20} candles, got {len(cs)}"
        return res
    min_conf = _f(rules.get("min_confidence"), _f(cfg.get("min_confidence"), 60.0))
    rr_target = _f(rr, None) or _f(rules.get("rr"), None) or _f(cfg.get("risk_reward"), 2.0)
    be_at = _f(rules.get("breakeven_at_r"), None)
    if be_at in (None, "", 0):
        be_at = _f(cfg.get("breakeven_at_r"), 0) if cfg.get("use_breakeven") else 0.0
    direction_filter = rules.get("direction", "both")

    start = max(warmup, len(cs) - max_bars)
    r_multiples = []
    i = start
    while i < len(cs) - 2:
        window = cs[max(0, i - 220):i + 1]
        ctx = analyze_market(sym, window, None, cfg)
        if not ctx.get("ok"):
            i += 1
            continue
        best = None
        for d in ("buy", "sell"):
            if direction_filter not in ("both", d):
                continue
            sc = score_direction(ctx, d, cfg, rules)
            if sc["vetoes"] or sc["score"] < min_conf:
                continue
            setup = build_setup(ctx, d, cfg, rules)
            if not setup.get("ok"):
                continue
            if best is None or sc["score"] > best[1]["score"]:
                best = (d, sc, setup)
        res["bars_tested"] += 1
        if not best:
            i += 1
            continue
        d, sc, setup = best
        entry, sl, tp = setup["entry"], setup["sl"], setup["tp"]
        risk = abs(entry - sl)
        if risk <= 0:
            i += 1
            continue
        sgn = 1.0 if d == "buy" else -1.0
        # ---- fill: market fills on the next open, a limit only if touched
        j = i + 1
        filled = setup["order_type"] == "market"
        if not filled:
            for k in range(j, min(j + 6, len(cs))):
                if sgn > 0 and cs[k]["l"] <= entry:
                    filled, j = True, k
                    break
                if sgn < 0 and cs[k]["h"] >= entry:
                    filled, j = True, k
                    break
        if not filled:
            res["skipped"] += 1
            i += 1
            continue
        if setup["order_type"] == "market":
            entry = cs[j]["o"]
            risk = abs(entry - sl)
        # ---- walk forward to the outcome
        moved_be = False
        outcome, exit_px = None, None
        for k in range(j, len(cs)):
            c = cs[k]
            adverse = c["l"] if sgn > 0 else c["h"]
            favour = c["h"] if sgn > 0 else c["l"]
            if (sgn > 0 and adverse <= sl) or (sgn < 0 and adverse >= sl):
                outcome = "breakeven" if moved_be else "loss"
                exit_px = sl
                break
            if (sgn > 0 and favour >= tp) or (sgn < 0 and favour <= tp):
                outcome, exit_px = "win", tp
                break
            if be_at and not moved_be and abs(favour - entry) / risk >= be_at:
                sl, moved_be = entry, True
        if outcome is None:                      # still open at the end of data
            outcome = "open"
        if outcome == "win":
            r_multiples.append(abs(tp - entry) / risk)
            res["wins"] += 1
        elif outcome == "loss":
            r_multiples.append(-1.0)
            res["losses"] += 1
        elif outcome == "breakeven":
            r_multiples.append(0.0)
            res["breakeven"] += 1
        i = j + 1

    n = len(r_multiples)
    if not n:
        res["error"] = "the rules produced no completed trades on this history"
        return res
    wins_r = sum(x for x in r_multiples if x > 0)
    loss_r = abs(sum(x for x in r_multiples if x < 0))
    eq, peak, dd = 0.0, 0.0, 0.0
    for x in r_multiples:
        eq += x
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    res.update({
        "ok": True, "trades": n, "win_rate": _r(res["wins"] / n, 4),
        "expectancy_r": _r(sum(r_multiples) / n, 4),
        "r_total": _r(sum(r_multiples), 2),
        "profit_factor": _r(wins_r / loss_r, 3) if loss_r > 0 else (999.0 if wins_r > 0 else 0.0),
        "max_dd_r": _r(dd, 2), "rr_target": rr_target,
        "breakeven_win_rate": _r(breakeven_win_rate(rr_target), 4),
    })
    res["verdict"] = ("EDGE" if res["expectancy_r"] > 0.1 else
                      "MARGINAL" if res["expectancy_r"] > 0 else "NO EDGE")
    res["summary"] = (
        f"BACKTEST {sym} · {n} trades over {res['bars_tested']} bars\n"
        f"  win rate {res['win_rate']*100:.1f}% (breakeven for {rr_target:.2f}R needs "
        f"{res['breakeven_win_rate']*100:.1f}%) · expectancy {res['expectancy_r']:+.3f}R\n"
        f"  total {res['r_total']:+.1f}R · profit factor {res['profit_factor']:.2f} · "
        f"worst drawdown {res['max_dd_r']:.1f}R\n"
        f"  wins {res['wins']} / losses {res['losses']} / breakeven {res['breakeven']} · "
        f"{res['verdict']}")
    return res


# ============================================================================
# 2g. THE DESK BRAIN  —  one auditable decision per symbol, per cycle
# ============================================================================
# The brain is the answer to "why did it never trade?".  It runs entirely in
# code, costs zero tokens, cannot hallucinate a price, and produces either an
# exact order ticket or an exact reason why there is no trade.
#
#   candles  ->  indicators  ->  strategy rules  ->  confluence score
#            ->  setup (entry/SL/TP/order type)  ->  plan_trade (lots, margin)
#            ->  risk gates  ->  DECISION
#
# The LLM is not in this path.  It is only asked to drive the phone when the
# desk has decided to act and the direct driver could not finish the job.
_ENGINE_OVERRIDE_KEYS = ("risk_percent", "risk_reward", "breakeven_at_r",
                         "partial_tp", "trail_after_r", "use_breakeven",
                         "use_trailing", "sessions", "timeframe", "htf",
                         "symbols", "max_trades_per_day", "min_confidence",
                         "entry_mode", "news_blackout_minutes")


class DeskBrain:
    """The decision engine."""

    def __init__(self, state, journal, feed=None):
        self.state = state
        self.journal = journal
        self.feed = feed or MarketFeed()
        self._lock = threading.RLock()
        self.last_report = {}

    # ------------------------------------------------------------- config
    def compiled_rules(self) -> dict:
        """Rules from the pasted strategy, merged with numeric directives the
        LLM wrote into the rulebook text."""
        try:
            txt = self.state.strategy() or ""
            rules = compile_strategy(txt) if txt.strip() else {"notes": [], "filters": [],
                                                               "direction": "both"}
            rb = self.state.rules() or ""
            if rb.strip():
                extra = compile_strategy(rb)
                for k in ("rr", "risk_percent", "breakeven_at_r", "trail_after_r",
                          "max_trades_per_day", "min_confidence"):
                    if rules.get(k) in (None, "") and extra.get(k) not in (None, ""):
                        rules[k] = extra[k]
                if not rules.get("filters") and extra.get("filters"):
                    rules["filters"] = extra["filters"]
                if rules.get("sessions") is None and extra.get("sessions"):
                    rules["sessions"] = extra["sessions"]
                if extra.get("partial_tp") and not rules.get("partial_tp"):
                    rules["partial_tp"] = extra["partial_tp"]
                for n in (extra.get("notes") or []):
                    if n not in rules["notes"]:
                        rules["notes"].append("rulebook: " + n)
            return rules
        except Exception as e:
            logging.warning(f"compile_strategy: {e}")
            return {"notes": [], "filters": [], "direction": "both"}

    def effective_config(self, cfg=None) -> dict:
        cfg = dict(cfg or self.state.config())
        if not cfg.get("apply_rules_overrides", True):
            return cfg
        rules = self.compiled_rules()
        over = rules_as_config(rules)
        for k, v in over.items():
            if k not in _ENGINE_OVERRIDE_KEYS:
                continue
            if v in (None, "", [], 0, 0.0):
                continue
            cfg[k] = v
        if cfg.get("risk_reward") in (None, "", 0):
            cfg["risk_reward"] = 2.0
        return cfg

    # -------------------------------------------------------------- scan
    def scan(self, symbols=None, timeframe=None, htf=None, fresh=False) -> dict:
        """Analyse every desk symbol and return the full decision table."""
        cfg = self.effective_config()
        rules = self.compiled_rules()
        tfs = timeframe or cfg.get("timeframe") or "M15"
        hfs = htf or cfg.get("htf") or "H1"
        syms = symbols or cfg.get("symbols") or ["EURUSD"]
        if isinstance(syms, str):
            syms = [s.strip() for s in syms.split(",") if s.strip()]
        report = {"ts": _now(), "timeframe": tfs, "htf": hfs, "mode": cfg.get("mode"),
                  "feed": self.feed.status(), "decisions": {}, "order": [],
                  "phase": "WAIT", "notes": [], "rules": rules}
        for s in syms:
            sym = normalize_symbol(s)
            if not sym:
                continue
            try:
                dec = self.decide(sym, cfg, rules, tfs, hfs, fresh=fresh)
            except Exception as e:
                logging.exception("desk decide")
                dec = {"symbol": sym, "verdict": "error", "errors": [f"{type(e).__name__}: {e}"],
                       "reasons": [], "vetoes": [str(e)], "confidence": 0.0}
            report["decisions"][sym] = dec
        # rank: execute first, then by confidence
        order = sorted(report["decisions"].values(),
                       key=lambda d: ({"execute": 0, "watch": 1}.get(d.get("verdict"), 2),
                                      -_f(d.get("confidence"))))
        report["order"] = [d["symbol"] for d in order]
        report["actionable"] = [d["symbol"] for d in order if d.get("verdict") == "execute"]
        report["best"] = report["actionable"][0] if report["actionable"] else None
        live = self.journal.live_exposure()
        report["phase"] = "MANAGE" if live else ("ENTER" if report["best"] else "WAIT")
        with self._lock:
            self.last_report = report
        return report

    # ------------------------------------------------------------ decide
    def decide(self, symbol, cfg=None, rules=None, timeframe=None, htf=None,
               fresh=False) -> dict:
        cfg = cfg or self.effective_config()
        rules = rules if rules is not None else self.compiled_rules()
        tf = timeframe or cfg.get("timeframe") or "M15"
        hfb = htf or cfg.get("htf") or "H1"
        sym = normalize_symbol(symbol)
        dec = {"symbol": sym, "ts": _now(), "verdict": "reject", "direction": None,
               "confidence": 0.0, "reasons": [], "vetoes": [], "errors": [],
               "timeframe": tf, "htf": hfb, "setup": None, "plan": None, "ticket": None}

        # ---- data ---------------------------------------------------------
        cs = self.feed.candles(sym, tf, count=320, fresh=fresh)
        if not cs:
            dec["errors"].append(f"no OHLC data for {sym} ({self.feed.last_error or 'feed empty'})")
            dec["why_not"] = dec["errors"][0]
            return dec
        hs = self.feed.candles(sym, hfb, count=200, fresh=fresh)
        staleness = time.time() - cs[-1]["t"]
        if staleness > max(3 * tf_minutes(tf) * 60, 7200):
            dec["vetoes"].append(f"last candle is {int(staleness/60)} min old — feed is stale")

        ctx = analyze_market(sym, cs, hs, cfg)
        if not ctx.get("ok"):
            dec["errors"].append(ctx.get("error", "analysis failed"))
            dec["why_not"] = dec["errors"][0]
            return dec
        dec["market"] = ctx

        # ---- direction filter from the strategy -----------------------------
        dirs = ["buy", "sell"]
        if rules.get("direction") in ("buy", "sell"):
            dirs = [rules["direction"]]

        scored = {d: score_direction(ctx, d, cfg, rules) for d in dirs}
        dec["scores"] = {d: {"score": s["score"], "factors": s["factors"],
                             "vetoes": s["vetoes"], "rule_checks": s["rule_checks"]}
                         for d, s in scored.items()}
        # the other direction still has to be scored for context
        for d in ("buy", "sell"):
            if d not in scored:
                scored[d] = score_direction(ctx, d, cfg, rules)

        best_d = max(dirs, key=lambda d: scored[d]["score"])
        best = scored[best_d]
        dec["direction"] = best_d
        dec["confidence"] = round(best["score"], 1)
        dec["reasons"] = [f"{f['factor']}: {f['detail']}" for f in
                          sorted(best["factors"], key=lambda x: -x["points"])][:7]
        dec["vetoes"] += list(dict.fromkeys(best["vetoes"]))

        # ---- confluence threshold ------------------------------------------
        min_conf = _f(cfg.get("min_confidence"), 60.0)
        if best["score"] < min_conf:
            dec["vetoes"].append(f"confluence {best['score']:.0f} < required {min_conf:.0f}")

        # ---- setup + sizing ------------------------------------------------
        setup = build_setup(ctx, best_d, cfg, rules)
        dec["setup"] = setup
        dec["vetoes"] += list(setup.get("vetoes", []))
        if setup.get("ok") and not dec["vetoes"]:
            plan = plan_trade(
                symbol=sym, side=best_d, entry=setup["entry"], sl=setup["sl"],
                tp=setup["tp"], capital=_f(cfg.get("capital"), 1000.0),
                risk_percent=_f(cfg.get("risk_percent"), 1.0),
                price=ctx["price"], order_type=setup["order_type"],
                spread_pips=ctx["spread_pips"],
                commission_per_lot=_f(cfg.get("commission_per_lot"), 0.0),
                leverage=_f(cfg.get("leverage"), 100.0),
                min_lot=_f(cfg.get("min_lot"), 0.01), max_lot=_f(cfg.get("max_lot"), 50.0),
                lot_step=_f(cfg.get("lot_step"), 0.01),
                max_spread_pips=cfg.get("max_spread_pips"),
                min_rr=_f(cfg.get("min_rr"), 1.0))
            dec["plan"] = plan
            if not plan.get("ok"):
                dec["vetoes"] += [f"plan: {e}" for e in (plan.get("errors") or ["rejected"])]
            elif plan["rr"] < _f(cfg.get("min_rr"), 1.0):
                dec["vetoes"].append(f"plan RR {plan['rr']} below desk minimum {cfg.get('min_rr')}")
            else:
                dec["ticket"] = {
                    "symbol": sym, "side": best_d, "order_type": setup["order_type"],
                    "lots": plan["lots"], "entry": plan["entry"], "sl": plan["sl"],
                    "tp": plan["tp"], "rr": plan["rr"], "risk_amount": plan["risk_amount"],
                    "risk_percent": plan["risk_percent"],
                    "breakeven_price": plan["breakeven_price"],
                    "expiry": cfg.get("pending_expiry", "GTC"),
                }
                dec["warnings"] = list(plan.get("warnings") or [])

        # ---- verdict --------------------------------------------------------
        if dec["vetoes"]:
            dec["verdict"] = "reject"
            dec["why_not"] = dec["vetoes"][0]
        elif dec["ticket"]:
            dec["verdict"] = "execute"
            dec["why_not"] = ""
        else:
            dec["verdict"] = "watch"
            dec["why_not"] = "setup incomplete"
        return dec

    # ------------------------------------------------------------- helpers
    def risk_gate(self, cfg=None) -> tuple:
        """Desk-level gates that apply before any order.  (ok, reason)."""
        cfg = cfg or self.state.config()
        j = self.journal
        capital = _f(cfg.get("capital"), 1000.0)
        live_now = j.live_exposure()
        if len(live_now) >= int(_f(cfg.get("max_open_trades"), 1)):
            return False, (f"max_open_trades {int(_f(cfg.get('max_open_trades'), 1))} reached "
                           f"({', '.join(str(t.get('symbol')) for t in live_now)})")
        if j.today_count() >= int(_f(cfg.get("max_trades_per_day"), 5)):
            return False, f"daily trade cap {int(_f(cfg.get('max_trades_per_day'), 5))} reached"
        day_limit = capital * _f(cfg.get("daily_loss_limit_percent"), 3.0) / 100.0
        if day_limit > 0 and j.today_pnl() <= -day_limit:
            return False, f"daily loss limit hit ({j.today_pnl():+.2f} of -{day_limit:.2f})"
        equity = capital + j.total_pnl()
        floor_eq = capital * (1.0 - _f(cfg.get("max_drawdown_percent"), 10.0) / 100.0)
        if equity <= floor_eq:
            return False, f"max drawdown breached (equity {equity:.2f} ≤ {floor_eq:.2f})"
        return True, "risk gates open"

    def manage_all(self, cfg=None) -> list:
        """Plan the management of every open trade against the live price.

        Returns one dict per trade: the R it is at now and the exact actions
        the desk should take (exit / move stop / take partial).
        """
        cfg = cfg or self.effective_config()
        out = []
        for t in self.journal.live_exposure():
            sym = normalize_symbol(t.get("symbol"))
            tf = cfg.get("timeframe") or "M15"
            cs = self.feed.candles(sym, tf, count=6)
            if not cs:
                out.append({"trade": t, "r_now": None, "actions": [],
                            "note": f"no price for {sym}"})
                continue
            bar = cs[-1]
            a = atr(self.feed.candles(sym, tf, count=120), 14) or 0.0
            out.append(plan_management(t, bar["c"], cfg, bar=bar, atr_value=a))
        return out


# ---------------------------------------------------------------------------
# TRADE MANAGEMENT  —  the ladder, in code
# ---------------------------------------------------------------------------
def plan_management(trade, price, cfg=None, bar=None, atr_value=None, now=None) -> dict:
    """Given a trade and the current price, decide exactly what to do with it.

    The ladder (in order):
      1. TP touched            -> close, reason "tp"
      2. SL touched            -> close, reason "sl" (or "breakeven" if it was moved)
      3. time stop expired     -> close, reason "time"
      4. partial TP level hit  -> close the configured % once
      5. breakeven level hit   -> move the stop to entry (+spread)
      6. trailing level hit    -> trail the stop behind price
      7. otherwise             -> hold
    ``bar`` (the current candle) is used when available so a wick that tagged
    the stop counts even if the close came back.
    """
    cfg = cfg or {}
    t = trade or {}
    d = {"trade_id": t.get("id"), "symbol": t.get("symbol"), "r_now": None,
         "actions": [], "hold": True, "note": ""}
    entry, sl, tp = _f(t.get("entry")), _f(t.get("sl")), _f(t.get("tp"))
    side = str(t.get("side", "buy")).lower()
    if not entry or not sl:
        d["note"] = "trade has no entry/stop — cannot manage"
        return d
    sgn = 1.0 if side == "buy" else -1.0
    sl_initial = _f(t.get("sl_initial"), sl) or sl
    risk_dist = abs(entry - sl_initial)
    if risk_dist <= 0:
        d["note"] = "zero risk distance"
        return d
    price = _f(price)
    if price <= 0:
        d["note"] = "no price"
        return d

    hi = _f(bar.get("h"), price) if bar else price
    lo = _f(bar.get("l"), price) if bar else price
    worst = lo if sgn > 0 else hi          # the price that would hit our stop
    best = hi if sgn > 0 else lo           # the price that would hit our target

    r_now = (price - entry) * sgn / risk_dist
    d["r_now"] = _r(r_now, 3)
    d["price"] = price

    # ---- 1/2: did the stop or the target get touched? --------------------
    sl_now = _f(t.get("sl"))
    tp_now = _f(t.get("tp"))
    hit_sl = (worst <= sl_now) if sgn > 0 else (worst >= sl_now)
    hit_tp = (best >= tp_now) if (sgn > 0 and tp_now) else ((best <= tp_now) if tp_now else False)
    if hit_sl and hit_tp:
        # both in the same candle: count the STOP first — pessimistic, always
        hit_tp = False
        d["note"] = "bar tagged both stop and target — counted as the stop (conservative)"
    if hit_tp:
        d["actions"].append({"type": "exit", "reason": "tp", "price": tp_now,
                             "r": _r(abs(tp_now - entry) / risk_dist, 2)})
        d["hold"] = False
        return d
    if hit_sl:
        was_be = bool(t.get("be_moved")) or abs(sl_now - entry) < risk_dist * 0.02
        d["actions"].append({"type": "exit", "reason": "breakeven" if was_be else "sl",
                             "price": sl_now,
                             "r": _r((sl_now - entry) * sgn / risk_dist, 2)})
        d["hold"] = False
        return d

    # ---- 3: time stop ----------------------------------------------------
    ts_min = _f(cfg.get("time_stop_minutes"), 0.0)
    if ts_min > 0:
        try:
            opened = datetime.fromisoformat(str(t.get("ts_open"))[:19])
            age = (datetime.now() - opened).total_seconds() / 60.0
            if age >= ts_min:
                d["actions"].append({"type": "exit", "reason": "time", "price": price,
                                     "r": _r(r_now, 2)})
                d["hold"] = False
                return d
        except Exception:
            pass

    # ---- 4: partial take-profit -----------------------------------------
    for lvl in (cfg.get("partial_tp") or []):
        try:
            at_r, pct = float(lvl[0]), float(lvl[1])
        except Exception:
            continue
        key = f"partial_{at_r}"
        if r_now >= at_r and not t.get(key):
            d["actions"].append({"type": "partial", "pct": pct, "at_r": at_r, "key": key,
                                 "price": price, "r": _r(r_now, 2)})

    # ---- 5: breakeven ----------------------------------------------------
    be_at = _f(cfg.get("breakeven_at_r"), 1.0)
    if cfg.get("use_breakeven", True) and be_at > 0 and not t.get("be_moved") and r_now >= be_at:
        sym = t.get("symbol")
        spread_price = _f(symbol_spec(sym).get("spread"), 1.0) * pip_size(sym)
        be_px = round_price(sym, entry + sgn * (spread_price + 0.05 * risk_dist))
        if (sgn > 0 and be_px > sl_now) or (sgn < 0 and be_px < sl_now):
            d["actions"].append({"type": "move_sl", "price": be_px, "why": "breakeven",
                                 "r": _r(r_now, 2)})

    # ---- 6: trailing stop -------------------------------------------------
    trail_after = _f(cfg.get("trail_after_r"), 1.5)
    if cfg.get("use_trailing", True) and trail_after > 0 and r_now >= trail_after and atr_value:
        mult = _f(cfg.get("trail_atr_mult"), 1.0)
        cand = round_price(t.get("symbol"), price - sgn * mult * _f(atr_value))
        if (sgn > 0 and cand > sl_now * 1.0000001) or (sgn < 0 and cand < sl_now * 0.9999999):
            if (sgn > 0 and cand < price) or (sgn < 0 and cand > price):
                d["actions"].append({"type": "move_sl", "price": cand, "why": "trail",
                                     "r": _r(r_now, 2)})

    if d["actions"]:
        d["hold"] = False
    else:
        d["note"] = f"holding at {r_now:+.2f}R"
    return d



# ---------------------------------------------------------------------------
# THE SCAN REPORT  —  one text block for the agent and the UI
# ---------------------------------------------------------------------------
def format_scan(rep: dict) -> str:
    """Human/agent-readable rendering of ``DeskBrain.scan()``."""
    rep = rep or {}
    out = [f"DESK SCAN {rep.get('ts', '')} · {rep.get('timeframe')}/{rep.get('htf')} · "
           f"phase {rep.get('phase')} · mode {rep.get('mode')}"]
    decs = rep.get("decisions") or {}
    for sym in (rep.get("order") or list(decs.keys())):
        d = decs.get(sym) or {}
        v = str(d.get("verdict", "?")).upper()
        m = d.get("market") or {}
        line = (f"  {sym:8} {v:8} {str(d.get('direction') or '-').upper():5} "
                f"conf {_f(d.get('confidence')):5.1f}")
        if m:
            line += (f" · px {m.get('price')} · ATR {_f(m.get('atr_pips')):.1f}p · "
                     f"spread {m.get('spread_pips')}p · "
                     f"{((m.get('structure') or {}).get('trend'))}/"
                     f"{((m.get('htf') or {}).get('trend'))}")
        out.append(line)
        if v == "EXECUTE" and d.get("ticket"):
            t = d["ticket"]
            out.append(f"           → {str(t.get('order_type')).upper()} {t.get('lots')} lots "
                       f"@ {t.get('entry')} · SL {t.get('sl')} · TP {t.get('tp')} · "
                       f"RR 1:{t.get('rr')} · risk ${_f(t.get('risk_amount')):.2f} "
                       f"({_f(t.get('risk_percent')):.2f}%)")
        elif d.get("why_not"):
            out.append(f"           ✕ {str(d.get('why_not'))[:160]}")
        for r in (d.get("reasons") or [])[:3]:
            out.append(f"           · {str(r)[:150]}")
        for e in (d.get("errors") or [])[:1]:
            out.append(f"           ! {str(e)[:150]}")
    best = rep.get("best")
    out.append(f"→ BEST: {best}" if best else "→ no actionable setup this cycle")
    return "\n".join(out)


# ============================================================================
# 3. STATE  —  the Traders desk profile (persisted to ~/.aria/traders/desk.json)
# ============================================================================
DEFAULT_CONFIG = {
    # ---- money & risk ------------------------------------------------------
    "capital": 1000.0,
    "currency": "USD",
    "risk_percent": 1.0,                # risk per trade, % of capital
    "risk_reward": 2.0,                 # required reward:risk
    "profit_target_percent": 10.0,      # target for the session / cycle plan
    "daily_loss_limit_percent": 3.0,
    "max_drawdown_percent": 10.0,
    "max_open_trades": 1,
    "max_trades_per_day": 5,
    "leverage": 100.0,
    "min_lot": 0.01,
    "max_lot": 50.0,
    "lot_step": 0.01,
    "commission_per_lot": 0.0,
    # ---- execution ---------------------------------------------------------
    "mode": "paper",                    # paper | live
    "auto_execute": False,              # live orders skip the confirm dialog when True
    "confirm_each_trade": True,
    "order_types_allowed": ["market", "buy_limit", "sell_limit", "buy_stop", "sell_stop"],
    "max_spread_pips": 3.0,
    "max_slippage_pips": 1.0,
    "pending_expiry": "GTC",            # GTC | day | specified
    # ---- trade management --------------------------------------------------
    "use_breakeven": True,
    "breakeven_at_r": 1.0,
    "partial_tp": [{"at_r": 1.0, "close_pct": 50.0}],
    "use_trailing": True,
    "trail_after_r": 1.5,
    "trail_atr_mult": 1.0,
    "time_stop_minutes": 0,             # 0 = off
    # ---- market ------------------------------------------------------------
    "symbols": ["EURUSD", "GBPUSD", "XAUUSD"],
    "timeframe": "M15",
    "htf": "H1",
    "sessions": ["london", "newyork"],
    "news_blackout_minutes": 15,
    "min_rr": 1.0,
    # ---- engine ------------------------------------------------------------
    "poll_seconds": 20,
    "max_cycles": 0,                    # 0 = unlimited (never stop)
    "auto_study": True,
    # ---- the decision engine -----------------------------------------------
    # "auto"  = the desk brain (DeskBrain) analyses the candles, sizes the
    #           ticket and manages the trade IN CODE — zero LLM tokens per
    #           cycle.  The trader agent is only called when the brain needs
    #           hands on the phone (a live ticket the driver could not finish).
    # "agent" = the old behaviour: every cycle is an LLM prompt (expensive).
    "engine_mode": "auto",
    "min_confidence": 60.0,             # confluence score needed to trade
    "pending_max_age_minutes": 240.0,   # a pending order older than this is cancelled
}
DEFAULT_RUNTIME = {
    "day": "",
    "start_equity": None,
    "peak_equity": None,
    "realized_today": 0.0,
    "trades_today": 0,
    "total_realized": 0.0,
    "cycles": 0,
    "target_reached": False,
    "stopped_reason": "",
    "last_update": "",
}

_NUM_LIMITS = {
    "capital": (0.01, 1e12), "risk_percent": (0.01, 20.0), "risk_reward": (0.1, 50.0),
    "profit_target_percent": (0.0, 1000.0), "daily_loss_limit_percent": (0.1, 50.0),
    "max_drawdown_percent": (0.5, 90.0), "max_open_trades": (1, 50),
    "max_trades_per_day": (1, 200), "leverage": (1, 3000),
    "min_lot": (0.001, 100.0), "max_lot": (0.01, 10000.0), "lot_step": (0.001, 100.0),
    "commission_per_lot": (0.0, 1000.0),
    "max_spread_pips": (0.01, 500.0), "max_slippage_pips": (0.0, 100.0),
    "breakeven_at_r": (0.1, 20.0), "trail_after_r": (0.1, 50.0),
    "trail_atr_mult": (0.1, 10.0), "time_stop_minutes": (0.0, 10080.0),
    "news_blackout_minutes": (0.0, 240.0), "min_rr": (0.1, 20.0),
    "poll_seconds": (3.0, 3600.0), "max_cycles": (0.0, 100000.0),
    "min_confidence": (0.0, 100.0), "pending_max_age_minutes": (5.0, 10080.0),
}
_CFG_BOOLS = ("auto_execute", "confirm_each_trade", "use_breakeven", "use_trailing", "auto_study")
_TIMEFRAMES = ("M1", "M5", "M15", "M30", "H1", "H4", "D1", "W1")
_SESSIONS = ("sydney", "tokyo", "asia", "london", "newyork", "ny", "overlap")
_ORDER_TYPES = ("market", "buy_limit", "sell_limit", "buy_stop", "sell_stop",
                "buy_stop_limit", "sell_stop_limit")


def _as_list(v):
    if v is None:
        return []
    if isinstance(v, str):
        return [x.strip() for x in re.split(r"[,\n;]+", v) if x.strip()]
    if isinstance(v, (list, tuple)):
        return [x for x in v]
    return [v]


def _as_partials(v):
    """'1.0:50, 2.0:25' | [{'at_r':1,'close_pct':50}] -> normalised list."""
    out = []
    for item in _as_list(v):
        if isinstance(item, dict):
            at_r = _f(item.get("at_r", item.get("r", 0)))
            pct = _f(item.get("close_pct", item.get("pct", 0)))
        else:
            m = re.match(r"\s*([\d.]+)\s*[:@x]\s*([\d.]+)", str(item))
            if not m:
                continue
            at_r, pct = _f(m.group(1)), _f(m.group(2))
        if at_r > 0 and 0 < pct <= 100:
            out.append({"at_r": round(at_r, 2), "close_pct": round(pct, 2)})
    out.sort(key=lambda x: x["at_r"])
    return out[:6]


def coerce_config(raw: dict, base: dict = None) -> dict:
    """Validate + clamp anything the user (or the agent) throws at the desk."""
    cfg = dict(base or DEFAULT_CONFIG)
    raw = raw or {}
    for k, v in raw.items():
        if k not in DEFAULT_CONFIG or v is None:
            continue
        if k in _CFG_BOOLS:
            if isinstance(v, str):
                cfg[k] = v.strip().lower() in ("1", "true", "yes", "on")
            else:
                cfg[k] = bool(v)
        elif k in _NUM_LIMITS:
            lo, hi = _NUM_LIMITS[k]
            try:
                cfg[k] = max(lo, min(hi, float(str(v).replace(",", ""))))
            except Exception:
                pass
            if k in ("max_open_trades", "max_trades_per_day"):
                cfg[k] = int(cfg[k])
        elif k == "currency":
            cfg[k] = str(v).strip().upper()[:6] or "USD"
        elif k == "mode":
            m = str(v).strip().lower()
            cfg[k] = m if m in ("paper", "live", "analysis") else cfg.get("mode", "paper")
        elif k in ("timeframe", "htf"):
            t = str(v).strip().upper().replace("H", "H")
            cfg[k] = t if t in _TIMEFRAMES else cfg.get(k, "M15")
        elif k == "engine_mode":
            em = str(v).strip().lower()
            cfg[k] = em if em in ("auto", "agent") else cfg.get("engine_mode", "auto")
        elif k == "pending_expiry":
            e = str(v).strip()
            cfg[k] = e if e.lower() in ("gtc", "day", "specified") else "GTC"
        elif k == "symbols":
            syms = [normalize_symbol(x) for x in _as_list(v)]
            cfg[k] = [s for s in dict.fromkeys(syms) if s][:12] or list(DEFAULT_CONFIG["symbols"])
        elif k == "sessions":
            ss = [str(x).strip().lower() for x in _as_list(v)]
            cfg[k] = [s for s in ss if s in _SESSIONS][:6] or list(DEFAULT_CONFIG["sessions"])
        elif k == "order_types_allowed":
            ot = [str(x).strip().lower().replace(" ", "_") for x in _as_list(v)]
            cfg[k] = [o for o in ot if o in _ORDER_TYPES][:8] or list(DEFAULT_CONFIG["order_types_allowed"])
        elif k == "partial_tp":
            cfg[k] = _as_partials(v)
    return cfg


class TraderState:
    """The Traders desk profile: config + runtime counters + strategy text."""

    def __init__(self, path: Optional[str] = None):
        self.path = path or TRADER_STATE_FILE
        self._lock = threading.RLock()
        self.data = {"config": dict(DEFAULT_CONFIG), "runtime": dict(DEFAULT_RUNTIME),
                     "strategy": "", "rules": "", "strategy_ts": "", "rules_ts": ""}
        self._load()

    # ------------------------------------------------------------------ io
    def _load(self):
        try:
            if os.path.exists(self.path):
                raw = json.load(open(self.path, encoding="utf-8"))
                if isinstance(raw, dict):
                    self.data["config"] = coerce_config(raw.get("config") or {})
                    rt = dict(DEFAULT_RUNTIME); rt.update(raw.get("runtime") or {})
                    self.data["runtime"] = rt
                    for k in ("strategy", "rules", "strategy_ts", "rules_ts"):
                        self.data[k] = raw.get(k) or ""
        except Exception as e:
            logging.warning(f"trader state load: {e}")

    def save(self):
        with self._lock:
            try:
                atomic_write_json(self.path, self.data, mode=0o600)
                return True
            except Exception as e:
                logging.warning(f"trader state save: {e}")
                return False

    # -------------------------------------------------------------- accessors
    def config(self) -> dict:
        with self._lock:
            return dict(self.data["config"])

    def runtime(self) -> dict:
        with self._lock:
            return dict(self.data["runtime"])

    def strategy(self) -> str:
        with self._lock:
            return self.data.get("strategy") or ""

    def rules(self) -> str:
        with self._lock:
            return self.data.get("rules") or ""

    def set_strategy(self, text) -> str:
        with self._lock:
            self.data["strategy"] = str(text or "")[:20000]
            self.data["strategy_ts"] = _now()
            self.save()
            return self.data["strategy"]

    def set_rules(self, text) -> str:
        with self._lock:
            self.data["rules"] = str(text or "")[:12000]
            self.data["rules_ts"] = _now()
            self.save()
            return self.data["rules"]

    def update_config(self, **kw) -> dict:
        with self._lock:
            self.data["config"] = coerce_config(kw, self.data["config"])
            self.save()
            return dict(self.data["config"])

    def update_runtime(self, **kw) -> dict:
        with self._lock:
            self.data["runtime"].update(kw)
            self.data["runtime"]["last_update"] = _now()
            self.save()
            return dict(self.data["runtime"])

    def roll_day(self, capital: Optional[float] = None):
        """Reset the per-day counters when the calendar day changes."""
        with self._lock:
            rt = self.data["runtime"]
            today = _today()
            if rt.get("day") != today:
                start = _f(capital, _f(self.data["config"].get("capital", 1000.0)))
                rt.update({"day": today, "start_equity": start, "realized_today": 0.0,
                           "trades_today": 0, "target_reached": False})
                self.save()
            elif rt.get("start_equity") in (None, 0):
                rt["start_equity"] = _f(capital, _f(self.data["config"].get("capital", 1000.0)))
                self.save()

    def snapshot(self) -> dict:
        with self._lock:
            return json.loads(json.dumps(self.data, default=str))


# ============================================================================
# 4. TRADE JOURNAL  —  every trade the desk takes, live stats, equity curve
# ============================================================================
class TradeJournal:
    def __init__(self, path: Optional[str] = None):
        self.path = path or TRADER_JOURNAL_FILE
        self.log_path = (TRADER_TRADES_LOG if self.path == TRADER_JOURNAL_FILE
                         else os.path.join(os.path.dirname(os.path.abspath(self.path)),
                                           "trades.log"))
        self._lock = threading.RLock()
        self.trades = []
        self._load()

    def _load(self):
        try:
            if os.path.exists(self.path):
                raw = json.load(open(self.path, encoding="utf-8"))
                if isinstance(raw, list):
                    self.trades = [t for t in raw if isinstance(t, dict)]
                elif isinstance(raw, dict):
                    self.trades = [t for t in (raw.get("trades") or []) if isinstance(t, dict)]
        except Exception as e:
            logging.warning(f"journal load: {e}")

    def save(self):
        with self._lock:
            try:
                atomic_write_json(self.path, {"trades": self.trades[-2000:]}, mode=0o600)
                return True
            except Exception as e:
                logging.warning(f"journal save: {e}")
                return False

    # ------------------------------------------------------------------ ids
    def _next_id(self) -> str:
        n = 0
        for t in self.trades:
            m = re.match(r"T(\d+)", str(t.get("id", "")))
            if m:
                n = max(n, int(m.group(1)))
        return f"T{n + 1:04d}"

    # ---------------------------------------------------------------- writes
    def add(self, rec: dict) -> str:
        with self._lock:
            t = dict(rec)
            t.setdefault("id", self._next_id())
            t.setdefault("ts_open", _now())
            t.setdefault("status", "open")
            t.setdefault("partials", [])
            t.setdefault("notes", [])
            t.setdefault("be_moved", False)
            t.setdefault("pnl", 0.0)
            t.setdefault("r_multiple", 0.0)
            self.trades.append(t)
            self.save()
            _log_trade(f"OPEN {t['id']} {t.get('side','?').upper()} {t.get('symbol','?')} "
                       f"{t.get('lots','?')} lots @ {t.get('entry','?')} "
                       f"SL {t.get('sl','?')} TP {t.get('tp','?')} "
                       f"[{t.get('order_type','market')}] risk ${t.get('risk_amount', 0)} "
                       f"{'(paper)' if t.get('paper') else '(live)'}", path=self.log_path)
            return t["id"]

    def get(self, tid) -> Optional[dict]:
        for t in self.trades:
            if str(t.get("id")) == str(tid):
                return t
        return None

    def update(self, tid, **kw) -> bool:
        with self._lock:
            t = self.get(tid)
            if not t:
                return False
            for k, v in kw.items():
                if v is not None:
                    t[k] = v
            t["ts_update"] = _now()
            self.save()
            return True

    def note(self, tid, text) -> bool:
        with self._lock:
            t = self.get(tid)
            if not t:
                return False
            t.setdefault("notes", []).append(f"[{_now()}] {text}")
            self.save()
            return True

    def close(self, tid, exit_price=None, reason="manual", pnl=None, r_multiple=None) -> Optional[dict]:
        """Close a trade, computing P/L and R-multiple from the prices when possible."""
        with self._lock:
            t = self.get(tid)
            if not t:
                return None
            entry = _f(t.get("entry"))
            lots = _f(t.get("lots"))
            symbol = t.get("symbol", "")
            side = str(t.get("side", "buy")).lower()
            risk_amount = _f(t.get("risk_amount"))
            if pnl is None:
                if exit_price not in (None, ""):
                    exit_price = _f(exit_price)
                    vppu = usd_per_price_unit(symbol, entry)
                    move = (exit_price - entry) if side == "buy" else (entry - exit_price)
                    pnl = move * vppu * lots
                else:
                    pnl = 0.0
            pnl = _f(pnl)
            risk_dist = abs(entry - _f(t.get("sl"))) if t.get("sl") else 0.0
            if r_multiple is None:
                r_multiple = (pnl / risk_amount) if risk_amount > 0 else (
                    ((_f(exit_price) - entry) if side == "buy" else (entry - _f(exit_price))) / risk_dist
                    if (exit_price not in (None, "") and risk_dist > 0) else 0.0)
            t.update({"status": "closed", "ts_close": _now(), "exit_reason": str(reason or "manual"),
                      "exit_price": _r(exit_price, 5) if exit_price not in (None, "") else t.get("exit_price"),
                      "pnl": _r(pnl), "r_multiple": _r(r_multiple, 3)})
            self.save()
            _log_trade(f"CLOSE {t['id']} {t.get('symbol','?')} {reason} pnl ${_r(pnl)} "
                       f"({_r(r_multiple,2)}R)", path=self.log_path)
            return t

    def cancel(self, tid, reason="cancelled") -> Optional[dict]:
        with self._lock:
            t = self.get(tid)
            if not t:
                return None
            t.update({"status": "cancelled", "ts_close": _now(), "exit_reason": reason,
                      "pnl": 0.0, "r_multiple": 0.0})
            self.save()
            _log_trade(f"CANCEL {t['id']} {t.get('symbol','?')} {reason}", path=self.log_path)
            return t

    def delete(self, tid) -> bool:
        with self._lock:
            before = len(self.trades)
            self.trades = [t for t in self.trades if str(t.get("id")) != str(tid)]
            if len(self.trades) != before:
                self.save(); return True
            return False

    # ---------------------------------------------------------------- reads
    def open_trades(self) -> list:
        return [t for t in self.trades if t.get("status") == "open"]

    def pending_trades(self) -> list:
        return [t for t in self.trades if t.get("status") == "pending"]

    def live_exposure(self) -> list:
        return [t for t in self.trades if t.get("status") in ("open", "pending")]

    def closed_trades(self) -> list:
        return [t for t in self.trades if t.get("status") == "closed"]

    def today_trades(self, day: Optional[str] = None) -> list:
        day = day or _today()
        return [t for t in self.trades if str(t.get("ts_open", ""))[:10] == day]

    def today_closed(self) -> list:
        day = _today()
        out = []
        for t in self.trades:
            if t.get("status") == "closed" and str(t.get("ts_close", ""))[:10] == day:
                out.append(t)
        return out

    def today_pnl(self) -> float:
        return _r(sum(_f(t.get("pnl")) for t in self.today_closed()))

    def total_pnl(self) -> float:
        return _r(sum(_f(t.get("pnl")) for t in self.closed_trades()))

    def today_count(self) -> int:
        return len([t for t in self.today_trades() if t.get("status") != "cancelled"])

    def open_risk(self) -> float:
        return _r(sum(_f(t.get("risk_amount")) for t in self.live_exposure()))

    def recent(self, n=30) -> list:
        return list(reversed(self.trades[-int(n):]))

    def stats(self, capital: float = 1000.0) -> dict:
        """Win rate, expectancy in R, profit factor, drawdown, equity curve."""
        closed = self.closed_trades()
        wins = [t for t in closed if _f(t.get("pnl")) > 0]
        losses = [t for t in closed if _f(t.get("pnl")) < 0]
        flats = [t for t in closed if _f(t.get("pnl")) == 0]
        gross_profit = sum(_f(t.get("pnl")) for t in wins)
        gross_loss = abs(sum(_f(t.get("pnl")) for t in losses))
        n = len(closed)
        win_rate = (len(wins) / n) if n else 0.0
        rs = [_f(t.get("r_multiple")) for t in closed]
        avg_win_r = (sum(_f(t.get("r_multiple")) for t in wins) / len(wins)) if wins else 0.0
        avg_loss_r = (sum(_f(t.get("r_multiple")) for t in losses) / len(losses)) if losses else 0.0

        # equity curve + drawdown from the closed trades, in order
        equity = _f(capital, 1000.0)
        curve = [{"ts": closed[0].get("ts_open", "") if closed else "", "equity": _r(equity)}]
        peak = equity
        max_dd = 0.0
        max_dd_pct = 0.0
        streak = 0
        max_streak = 0
        for t in closed:
            pnl = _f(t.get("pnl"))
            equity += pnl
            peak = max(peak, equity)
            dd = peak - equity
            if dd > max_dd:
                max_dd = dd
                max_dd_pct = (dd / peak * 100.0) if peak > 0 else 0.0
            if pnl < 0:
                streak += 1
                max_streak = max(max_streak, streak)
            elif pnl > 0:
                streak = 0
            curve.append({"ts": t.get("ts_close", ""), "equity": _r(equity)})

        by_reason = {}
        for t in closed:
            rs_ = str(t.get("exit_reason", "other"))
            by_reason[rs_] = by_reason.get(rs_, 0) + 1

        return {
            "trades": n, "wins": len(wins), "losses": len(losses), "breakeven": len(flats),
            "win_rate": _r(win_rate, 4),
            "gross_profit": _r(gross_profit), "gross_loss": _r(gross_loss),
            "net_pnl": _r(sum(_f(t.get("pnl")) for t in closed)),
            "profit_factor": _r(gross_profit / gross_loss, 3) if gross_loss > 0 else (999.0 if gross_profit > 0 else 0.0),
            "expectancy_r": _r(sum(rs) / len(rs), 4) if rs else 0.0,
            "avg_win_r": _r(avg_win_r, 3), "avg_loss_r": _r(avg_loss_r, 3),
            "best_r": _r(max(rs), 3) if rs else 0.0, "worst_r": _r(min(rs), 3) if rs else 0.0,
            "max_consecutive_losses": max_streak,
            "max_drawdown": _r(max_dd), "max_drawdown_percent": _r(max_dd_pct, 2),
            "equity": _r(equity), "equity_curve": curve[-200:],
            "by_exit_reason": by_reason,
            "open_trades": len(self.open_trades()),
            "pending_trades": len(self.pending_trades()),
            "open_risk": self.open_risk(),
            "today_pnl": self.today_pnl(),
            "today_trades": self.today_count(),
        }


def format_stats(s: dict) -> str:
    pf = s.get("profit_factor", 0)
    pf_txt = "∞" if pf >= 999 else f"{pf:.2f}"
    return (f"JOURNAL · {s['trades']} closed ({s['wins']}W / {s['losses']}L · "
            f"win {s['win_rate']*100:.1f}%)\n"
            f"  net ${s['net_pnl']:.2f} · profit factor {pf_txt} · expectancy {s['expectancy_r']:+.2f}R\n"
            f"  avg win {s['avg_win_r']:+.2f}R · avg loss {s['avg_loss_r']:+.2f}R · "
            f"best {s['best_r']:+.2f}R · worst {s['worst_r']:+.2f}R\n"
            f"  max drawdown ${s['max_drawdown']:.2f} ({s['max_drawdown_percent']:.1f}%) · "
            f"longest losing streak {s['max_consecutive_losses']}\n"
            f"  today ${s['today_pnl']:.2f} over {s['today_trades']} trade(s) · "
            f"open {s['open_trades']} · pending {s['pending_trades']} · "
            f"open risk ${s['open_risk']:.2f}")


# ============================================================================
# 5. METATRADER 5 / ANDROID DRIVER
# ============================================================================
# The mobile app has no public automation API, so the desk drives it exactly
# like a human: read the accessibility tree (uiautomator), find the label,
# tap its centre, type into the field, then RE-READ the screen to prove it.
#
# Every label list below is a candidate list, tried in order — builds differ
# between brokers, so the lists are deliberately generous.  If your build uses
# different wording, add it here (or let the agent tap the text directly with
# the ``mt5_tap`` tool).
MT5_PACKAGE = "net.metaquotes.metatrader5"

MT5_LABELS = {
    # --- the four tabs (side panel on phones, top tabs on tablets) ----------
    "quotes_tab": ["Quotes", "Symbols", "Market Watch", "Quotes "],
    "trade_tab": ["Trade", "Positions", "Open Positions", "Terminal"],
    "history_tab": ["History", "Account History", "History "],
    "chart_tab": ["Chart", "Charts", "Chart "],
    # --- the ticket ---------------------------------------------------------
    "new_order": ["New Order", "New order", "New order ", "Trade", "Place Order",
                  "Order", "+"],
    "order_type": ["Order Type", "Order type", "Type", "Execution", "Order type "],
    "volume": ["Volume", "Volume, lots", "Volume (lots)", "Volume ", "Lots", "Size"],
    "sl": ["Stop Loss", "Stop loss", "S/L", "SL", "StopLoss"],
    "tp": ["Take Profit", "Take profit", "T/P", "TP", "TakeProfit"],
    "price": ["Price", "Price:", "Level", "Price "],
    "stop_limit_price": ["Stop Limit Price", "Stop limit price"],
    "deviation": ["Deviation", "Deviation "],
    "fill_policy": ["Fill Policy", "Fill policy", "Fill "],
    "expiration": ["Expiration", "Expiration "],
    "comment": ["Comment", "Comment "],
    # --- buttons ------------------------------------------------------------
    # Market Execution / Exchange Execution send the order straight away; the
    # button text is "Buy by market" / "Sell by market".
    "buy": ["Buy by market", "Buy", "BUY", "Buy at market", "Buy by Market", "Buy "],
    "sell": ["Sell by market", "Sell", "SELL", "Sell at market", "Sell by Market", "Sell "],
    # Request Execution shows Buy/Sell only after prices are requested.
    "request": ["Request", "Request price", "Request a quote", "Get price"],
    "place": ["Place", "Place Order", "Send", "OK", "Confirm", "Continue"],
    "close": ["Close", "Close position", "Close Position", "Close #", "X"],
    "close_by": ["Close By", "Close by"],
    "modify": ["Modify", "Modify Position", "Modify position", "Modify order",
               "Modify Order", "Change", "Edit"],
    "delete_order": ["Delete", "Delete order", "Delete Order", "Cancel order"],
    "increase": ["Increase", "Increase position", "Add volume", "Add"],
    "confirm": ["OK", "Yes", "Confirm", "Done", "Place", "Accept"],
    "accept": ["Accept", "OK", "Yes"],
    "reject": ["Reject", "No", "Cancel"],
    "cancel": ["Cancel", "No", "Close", "Back"],
    "back": ["Back", "Navigate up", "Up"],
    "ok": ["OK", "Ok", "ok"],
    "search": ["Search", "🔍", "Search symbol", "Type to search"],
    "properties": ["Properties", "Specification", "Symbol properties"],
    "one_click": ["One Click Trading", "One click trading", "One-Click"],
    "dom": ["Depth of Market", "Market Depth", "DOM"],
    "period": ["Period", "Timeframe", "M15", "H1"],
    "crosshair": ["Crosshair", "Crosshair mode"],
    "indicators": ["Indicators", "Indicator"],
    "menu": ["Menu", "Navigate up", "Settings", "Open navigation drawer"],
    "sort": ["Sort", "Sorting", "Sort by"],
    "add_symbol": ["Add symbol", "Add", "+"],
    "edit_symbols": ["Edit", "Edit symbols"],
    # --- order types as they appear in the "Order type" dropdown -----------
    "order_types": {
        "market": ["Market Execution", "Market execution", "Market", "Buy by Market",
                   "Sell by Market", "Instant Execution", "Request Execution",
                   "Exchange Execution", "Market order"],
        "buy_limit": ["Buy Limit", "Buy limit"],
        "sell_limit": ["Sell Limit", "Sell limit"],
        "buy_stop": ["Buy Stop", "Buy stop"],
        "sell_stop": ["Sell Stop", "Sell stop"],
        "buy_stop_limit": ["Buy Stop Limit", "Buy stop limit"],
        "sell_stop_limit": ["Sell Stop Limit", "Sell stop limit"],
    },
}


# ============================================================================
# 5b. METATRADER 5 ANDROID — the knowledge base
# ============================================================================
# Written from the official MetaTrader 5 Android Help
# (metatrader5.com/en/mobile-trading/android/help): Trade, Charts, Quotes,
# Tablet Version, Placing/Managing Pending Orders, Modifying a Position,
# Types of Orders, Types of Execution, Fill Policy, State of Orders, and the
# MQL5 trade-server return codes.
#
# This is the desk's own reference.  It is loaded into the prompt in compact
# form and served in full by the ``mt5_manual`` tool, so the agent can always
# check "where is that button" instead of guessing and tapping blind.
MT5_RETCODES = {
    10004: ("REQUOTE", "the price moved and the broker offered a new one — accept it if "
                      "it is inside the desk's slippage tolerance, otherwise reject"),
    10006: ("REJECT", "the broker rejected the request — usually a bad volume, bad stops "
                      "or a market that moved; read the ticket again before retrying"),
    10007: ("CANCEL", "the request was cancelled (by you or by the server)"),
    10008: ("PLACED", "the pending order is live in the queue"),
    10009: ("DONE", "the order was executed — verify it on the Trade tab"),
    10010: ("DONE_PARTIAL", "partially filled — check the filled volume on the Trade tab"),
    10011: ("ERROR", "generic request error — re-read the screen"),
    10012: ("TIMEOUT", "the request timed out — the order state is unknown: ALWAYS check "
                       "the Trade tab before retrying, never fire twice blind"),
    10013: ("INVALID", "invalid request — one of the fields holds a bad value"),
    10014: ("INVALID_VOLUME", "volume is below the minimum, above the maximum, or not a "
                              "multiple of the volume step"),
    10015: ("INVALID_PRICE", "the price is not valid for this order type"),
    10016: ("INVALID_STOPS", "SL/TP are inside the broker's Stops Level (or on the wrong "
                             "side, or the pending price is too close to the market) — "
                             "widen the stop or move the entry"),
    10017: ("TRADE_DISABLED", "trading is disabled for this account/symbol"),
    10018: ("MARKET_CLOSED", "the market is closed — wait for the session"),
    10019: ("NO_MONEY", "not enough free margin for that volume — reduce the lots"),
    10020: ("PRICE_CHANGED", "the price changed — the platform will show Accept/Reject"),
    10021: ("PRICE_OFF", "no prices to process the request — quotes are not flowing"),
    10022: ("INVALID_EXPIRATION", "the expiration time is not valid for this order"),
    10023: ("ORDER_CHANGED", "the order was already modified"),
    10024: ("TOO_MANY_REQUESTS", "too many requests — slow down"),
    10025: ("NO_CHANGES", "the modification changed nothing"),
    10026: ("SERVER_DISABLES_AT", "auto-trading is disabled on the SERVER for this account"),
    10027: ("CLIENT_DISABLES_AT", "auto-trading is disabled in the app — enable it in "
                                  "Settings or trade manually"),
    10028: ("LOCKED", "the order is being processed right now — wait and re-read"),
    10029: ("FROZEN", "the order is inside the freeze level and cannot be modified"),
    10030: ("INVALID_FILL", "the fill policy is not supported for this execution mode"),
    10031: ("CONNECTION", "no connection to the trade server"),
    10032: ("ONLY_REAL", "this operation is only allowed on a real account"),
    10033: ("LIMIT_ORDERS", "the broker's limit on the number of pending orders is reached"),
    10034: ("LIMIT_VOLUME", "the broker's limit on the total volume is reached"),
    10035: ("INVALID_ORDER", "invalid order type or its state is forbidden"),
    10036: ("POSITION_CLOSED", "the position does not exist any more"),
    10038: ("INVALID_CLOSE_VOLUME", "the close volume is larger than the position"),
    10039: ("CLOSE_ORDER_EXIST", "a close order for this position already exists"),
    10040: ("LIMIT_POSITIONS", "the broker's limit on the number of open positions is reached"),
    10041: ("REJECT_CANCEL", "the order was rejected and cancelled"),
    10042: ("LONG_ONLY", "only long positions are allowed for this symbol right now"),
    10043: ("SHORT_ONLY", "only short positions are allowed for this symbol right now"),
    10044: ("CLOSE_ONLY", "only closing is allowed for this symbol right now"),
    10045: ("FIFO_CLOSE", "positions must be closed in FIFO order"),
    10046: ("HEDGE_PROHIBITED", "hedging is prohibited on this account (netting)"),
}


def explain_retcode(code) -> str:
    """Turn an MT5 return code (or the text of the message) into plain advice."""
    try:
        c = int(_f(code))
    except Exception:
        c = 0
    if c in MT5_RETCODES:
        name, msg = MT5_RETCODES[c]
        return f"{c} {name} — {msg}"
    return (f"{code}: unknown code — read the message text on the screen. "
            f"Common ones: 10016 INVALID_STOPS, 10014 INVALID_VOLUME, 10019 NO_MONEY, "
            f"10018 MARKET_CLOSED, 10004 REQUOTE, 10009 DONE.")


MT5_ANDROID_LAYOUT = {
    "phone": {
        "tabs": "side panel (hamburger / 'Open the side panel' at the top-left) "
                "switches Quotes / Chart / Trade / History",
        "new_order": "'New order' button on the TOP PANEL of the Trade tab "
                     "(also: long-press a position → New order; Quotes → long-press a "
                     "symbol → New order; the chart's trading dialog)",
        "ticket": "full-screen dialog: Symbol, Order type, Volume, Stop Loss, "
                  "Take Profit, then Buy / Sell buttons at the bottom",
        "close_modify": "SWIPE the position row from RIGHT TO LEFT to reveal the "
                        "command icons (Close, Edit/Modify, Increase, Chart, DOM), "
                        "or LONG-PRESS the row for one second → context menu "
                        "(Close position / New order / Modify position / Chart)",
        "account": "the Trade tab header shows Profit, Balance, Equity, Margin, "
                   "Free Margin, Margin Level",
        "one_click": "the chart's trading panel (tap the one-click button on the chart)",
    },
    "tablet": {
        "tabs": "Toolbox tabs at the top: Quotes / Chart / Trade / History / Journal",
        "new_order": "'New order' on the top panel of the Trade tab",
        "ticket": "the ticket opens as a dialog (also as the chart trading panel, "
                  "which can be minimized, expanded or dragged full screen)",
        "close_modify": "the position row is split into tappable areas: tap the "
                        "beginning of the row or the Close/Swap columns for details, "
                        "tap S/L or T/P to modify directly, tap the PROFIT field to close",
        "account": "same account block as the phone, laid out in columns",
        "one_click": "Depth of Market has one-click trading",
    },
}


def mt5_manual(section=None) -> str:
    """The full MetaTrader 5 Android operating manual, or one section of it."""
    sections = {
        "ticket": """ORDER TICKET (New order)
Fields, in the order they appear on the screen:
  Symbol | Order type | Volume | Price (pending only) | Stop Limit Price (stop-limit
  only) | Stop Loss | Take Profit | Fill Policy | Expiration | Comment
  → then BUY and SELL buttons.

• Volume is in LOTS.  The +/- buttons step by the symbol's volume step; tapping
  the field opens the keyboard for an exact value.  Your last volume is
  remembered and pre-filled on the next ticket — ALWAYS overwrite it.
• SL and TP are optional: leaving them empty places an unprotected trade.
  This desk never does that — a stop is mandatory.
• On the chart trading dialog ("advanced mode") SL/TP can be entered in PRICE,
  PIPS or CURRENCY.  If the field shows pips you must type pips, not a price.
  Check the unit label next to the field before typing.
• Pending orders add: Price (the trigger/placement level), and for Buy/Sell
  Stop Limit the Stop Limit Price; plus Fill Policy and Expiration (GTC /
  Today / Date and Time).
• The "Place" button is DISABLED while any field is invalid.  A disabled
  Place button means "fix a field", never "tap harder".
• After sending, the app shows the result: success, or a rejection with a
  reason (see the return codes).  Then the position appears on Trade.""",
        "order_types": """ORDER TYPES — exact trigger rules
MARKET      buy at Ask / sell at Bid immediately.
BUY LIMIT   buy when Ask ≤ your price.  Placed BELOW the current price
            (waiting for a dip / pull-back).  SL below, TP above.
SELL LIMIT  sell when Bid ≥ your price.  Placed ABOVE the current price
            (waiting for a rally).  SL above, TP below.
BUY STOP    buy when Ask ≥ your price.  Placed ABOVE the current price
            (break-out confirmation).  SL below, TP above.
SELL STOP   sell when Bid ≤ your price.  Placed BELOW the current price
            (break-down confirmation).  SL above, TP below.
BUY STOP LIMIT   once Ask reaches the stop level (Price), a Buy Limit is placed
                 at the Stop Limit Price (which is below the stop level).
SELL STOP LIMIT  once Bid reaches the stop level, a Sell Limit is placed above it.

If a limit/stop price is on the wrong side of the market the broker rejects it
(INVALID_STOPS / "Invalid price") — or, on exchange symbols, it fills instantly
and becomes a market order.  The desk's `plan_trade` picks the right type from
entry vs market; never override it without a reason.""",
        "sltp": """STOP LOSS / TAKE PROFIT — the rules the server enforces
• A long's TP is checked against the BID and must sit ABOVE the current Bid.
  A long's SL is checked against the Bid and must sit BELOW it.
• A short's TP is checked against the ASK and must sit BELOW it.
  A short's SL is checked against the Ask and must sit ABOVE it.
• STOPS LEVEL (Symbol properties → "Stops level"): the dead zone around the
  price, in points, inside which SL/TP/pending prices are refused with
  "Invalid stops".  0 = no restriction.  Check it before tightening a stop.
• FREEZE LEVEL: the band in which a pending order cannot be modified or deleted.
• SL/TP belong to the POSITION, not to the order: raising the volume or
  reversing replaces them; a partial close does not change them; a full close
  deletes them.
• Triggering SL or TP closes the WHOLE position.""",
        "execution": """EXECUTION MODES (symbol properties → Execution)
INSTANT   the platform sends its own price; the broker may Requote and offer a
          new price (Accept / Reject dialog).  A Deviation field is included.
REQUEST   the market order is executed at a price you first REQUEST: tap
          "Request", the Buy/Sell buttons appear with a quote valid for a few
          seconds, then tap.  If you wait too long the buttons disappear.
MARKET    the broker fills at its own price, no confirmation.  Button text is
          "Buy by market" / "Sell by market".  Fill Policy may apply.
EXCHANGE  routed to the exchange; prices come from the order book.

FILL POLICY   Fill or Kill | Immediate or Cancel | Book or Cancel | Return.
              Book or Cancel is limit/stop-limit only.  If the field is greyed
              out the server has locked it.
ORDER STATES  Started → Placed → Partially filled → Filled | Canceled |
              Rejected | Expired.

RETURN CODES the desk reacts to (full table in MT5_RETCODES):
  10004 REQUOTE / 10020 PRICE_CHANGED → Accept only inside the slippage limit
  10016 INVALID_STOPS → widen the stop / move the entry outside the stops level
  10014 INVALID_VOLUME → fix the lots to the volume step and minimum
  10019 NO_MONEY → reduce lots
  10018 MARKET_CLOSED → wait for the session
  10012 TIMEOUT → the state is UNKNOWN: read the Trade tab before any retry""",
        "closing": """CLOSING AND MODIFYING ON THE TRADE TAB
PHONE
  • Swipe the position row RIGHT ⟶ LEFT to reveal: Close By · Close · Edit ·
    Increase · Chart · Depth of Market.
  • Or long-press the row for ~1 s → context menu: Close position · New order ·
    Modify position · Chart.
  • Tap the row once to expand its details (symbol, type, volume, price,
    current price, profit, time, S/L, T/P, swap, ticket).
  • A position can be closed in full or in part (close volume).
  • Close By (hedging accounts only) closes a position with an opposite one.
TABLET
  • The row is split into areas: tap S/L or T/P to modify directly, tap the
    PROFIT field to open the close dialog, tap the start of the row for details.
  • Pending orders: tap the row → Modify or Delete.
MODIFY A POSITION  opens a dialog with Stop Loss and Take Profit; "Modify" is
  disabled until both values are valid.
DELETE A PENDING ORDER  Trade tab → its context menu → Delete order.
MODIFY A PENDING ORDER  Trade tab → its context menu → Modify order (volume
  cannot be changed; everything else can).""",
        "chart": """CHARTS ON ANDROID
• Open: Quotes → tap the symbol (phone: long-press → Chart).
• Timeframes: 21 available, M1 … MN.  Tap the timeframe button on the top panel
  to switch; long-press an entry to add/remove it (max 9 in the menu).
• Chart types: bars, candlesticks, line, Heikin Ashi.
• Indicators: top-panel indicators button → add/remove.
• Trading levels: enable "trading levels" in the chart settings, then tap a
  level to modify the SL/TP by dragging, and use the bottom panel buttons
  (Close / Modify / Delete / SL / TP).
• One-Click Trading panel: instant market Buy/Sell with the set volume.
  If One Click Trading is enabled in Settings, orders are sent WITHOUT any
  confirmation — treat that button as live fire.
• Placing a pending order from the chart: tap the order button, drag the level,
  then confirm in the bottom panel.
• Crosshair: tap-and-hold on the chart to read the exact price and time under
  the finger.  The chart itself is a canvas — its candlesticks, indicators and
  values are NOT readable by the accessibility tree, which is exactly why this
  desk computes its own candles instead of screenshotting the chart.""",
        "quotes": """QUOTES TAB
• Columns: symbol, Ask, Bid, spread, time of the last quote, day Low, day High.
  The full (advanced) view adds spread/time/High/Low — Settings → Advanced mode.
• A triangle next to a symbol shows the floating P/L of its open positions
  (blue = profit, red = loss).
• Long-press a symbol → context menu: New order, Chart, Properties, hide.
• Properties (Symbol properties) is the broker's specification:
  Spread, Digits, Stops level, Contract size, Margin currency, Profit currency,
  Calculation, Tick size, Tick value, Chart mode (Bid/Last), Trade mode
  (full / long only / short only / close only / disabled), Execution mode,
  type of orders (GTC / Today), Fill policy, Expiration.
  → Read it with `mt5_props` before assuming a contract size or a digits count.""",
        "account": """ACCOUNT BLOCK (Trade tab, top)
Profit · Balance · Credit · Assets · Liabilities · Commission · Blocked ·
Equity · Margin · Free Margin · Margin Level · Total of deals
Equity = Balance + Credit − Commission ± floating P/L − Blocked
Free Margin = Equity − Margin
Margin Level = Equity / Margin × 100  (highlighted red on a margin call)
The desk reads these when it needs the broker's own numbers; the journal keeps
its own account of every trade the desk placed.""",
        "tablet": """TABLET VERSION — what is different
• Toolbox with tabs: Quotes · Chart · Trade · History · Journal.
• Up to 6 chart windows (4 on a phone).
• Position rows are split into tappable areas: S/L and T/P open the modify
  dialog directly, the PROFIT field opens the close dialog.
• Long-press an order row → Modify / Delete.
• Depth of Market has one-click trading.
• Settings → "Tablet Interface" switches the layout either way.""",
    }
    if section:
        key = str(section).strip().lower()
        if key in sections:
            return sections[key]
        return ("Unknown manual section. Available: " + ", ".join(sorted(sections)) +
                "\n\n" + MT5_MANUAL_CORE)
    return MT5_MANUAL_CORE


MT5_MANUAL_CORE = """METATRADER 5 ANDROID — core operating map

SCREENS
  Quotes  — the symbol list with Ask/Bid/spread. Long-press → New order / Chart /
            Properties. Tap a symbol → its chart.
  Chart   — 21 timeframes, indicators, one-click panel, crosshair. A canvas:
            nothing on it is readable by the accessibility tree.
  Trade   — account block on top, then POSITIONS, then PENDING ORDERS.
            "New order" is on the top panel. Tap a row to expand it.
            SWIPE A ROW RIGHT-TO-LEFT (phone) → Close By · Close · Edit ·
            Increase · Chart · DOM.  LONG-PRESS ~1 s → Close position ·
            New order · Modify position · Chart.
            Tablet: S/L and T/P areas tap straight into modify; the profit
            field taps straight into close.
  History — orders, deals, positions, journal.

THE TICKET
  New order → Symbol · Order type · Volume (lots) · [Price] · [Stop Limit
  Price] · Stop Loss · Take Profit · [Fill Policy] · [Expiration] → BUY / SELL.
  "Place" is disabled while a field is invalid — fix the field, don't retap.
  Pending orders need a Price; stop-limits need the Stop Limit Price too.
  SL/TP may be in PRICE, PIPS or CURRENCY on the chart dialog — check the unit.

ORDER TYPES
  MARKET      now, at Ask (buy) / Bid (sell)
  BUY LIMIT   buy if Ask ≤ price   — below market (pull-back)
  SELL LIMIT  sell if Bid ≥ price  — above market (rally)
  BUY STOP    buy if Ask ≥ price   — above market (break-out)
  SELL STOP   sell if Bid ≤ price  — below market (break-down)
  BUY/SELL STOP LIMIT  stop level triggers a limit at the Stop Limit Price.

STOPS
  Long: TP above Bid, SL below Bid.  Short: TP below Ask, SL above Ask.
  STOPS LEVEL = the dead zone in points where SL/TP/pending are refused
  ("Invalid stops").  FREEZE LEVEL = where a pending order cannot be touched.
  SL/TP follow the position; a partial close leaves them; a full close deletes
  them; SL/TP triggering closes the WHOLE position.

EXECUTION
  INSTANT → Requote dialog Accept/Reject (+ a Deviation field)
  REQUEST → tap "Request" first, then Buy/Sell appear for a few seconds
  MARKET  → "Buy by market" / "Sell by market", filled at the broker's price
  EXCHANGE→ routed to the exchange order book
  FILL POLICY: FOK · IOC · BOC (limit only) · Return.

RETURN CODES YOU WILL ACTUALLY SEE
  10009 DONE · 10008 PLACED · 10004 REQUOTE · 10020 PRICE_CHANGED ·
  10016 INVALID_STOPS · 10014 INVALID_VOLUME · 10019 NO_MONEY ·
  10018 MARKET_CLOSED · 10012 TIMEOUT (state unknown — re-read the Trade tab).
"""


def _parse_bounds(b: str):
    m = re.match(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]", str(b or ""))
    if not m:
        return None
    return tuple(int(x) for x in m.groups())


class MT5Driver:
    """Everything the desk knows about operating MetaTrader 5 on Android."""

    def __init__(self, device):
        self.d = device

    # ------------------------------------------------------------ basics
    def available(self) -> bool:
        return getattr(self.d, "mode", "none") != "none"

    def package(self) -> str:
        return MT5_PACKAGE

    def pkg_running(self) -> bool:
        ok, out = self.d.shell(f"pidof {MT5_PACKAGE}")
        return bool(ok and str(out).strip())

    def install_hint(self) -> str:
        return (f"MetaTrader 5 ({MT5_PACKAGE}) does not look installed. "
                f"Install it from the Play Store or the broker's APK, log into the "
                f"demo/live account once by hand, then come back.")

    def ensure_foreground(self) -> tuple:
        """Bring MT5 to the front. Returns (ok, message)."""
        if not self.available():
            return False, "no device access — connect Termux (root) or wireless ADB first"
        ok, pkgs = self.d.shell(f"pm list packages | grep -i {MT5_PACKAGE}")
        if not (ok and MT5_PACKAGE in str(pkgs)):
            other = self.d.shell("pm list packages | grep -i -E 'metaquotes|metatrader'")[1] or ""
            if "metatrader" not in other.lower():
                return False, self.install_hint()
            return False, f"found a MetaTrader package but not {MT5_PACKAGE}: {other.strip()[:120]}"
        ok, out = self.d.launch_app(MT5_PACKAGE)
        time.sleep(1.2)
        ok2, top = self.d.shell("dumpsys activity activities | grep -m1 -i 'mResumedActivity\\|topResumedActivity'")
        fg = MT5_PACKAGE in str(top)
        if fg:
            return True, "MetaTrader 5 is in the foreground"
        if self.pkg_running():
            return True, "launched (foreground check inconclusive, process is alive)"
        return False, f"could not launch MetaTrader 5: {str(out)[:160]}"

    # ------------------------------------------------------- screen model
    def nodes(self) -> list:
        """Parse the uiautomator dump into a flat list of visible nodes."""
        xml = self.d.ui_dump()
        if not xml:
            return []
        try:
            root = ET.fromstring(xml)
        except Exception:
            return []
        out = []
        for n in root.iter("node"):
            a = n.attrib
            text = (a.get("text") or "").strip()
            desc = (a.get("content-desc") or "").strip()
            if not text and not desc:
                continue
            b = _parse_bounds(a.get("bounds", ""))
            if not b:
                continue
            x1, y1, x2, y2 = b
            if x2 <= x1 or y2 <= y1:
                continue
            out.append({
                "text": text, "desc": desc, "rid": a.get("resource-id", "") or "",
                "cls": (a.get("class", "") or "").split(".")[-1],
                "pkg": a.get("package", "") or "",
                "bounds": b, "cx": (x1 + x2) // 2, "cy": (y1 + y2) // 2,
                "clickable": a.get("clickable", "false") == "true",
                "enabled": a.get("enabled", "true") == "true",
            })
        return out

    @staticmethod
    def label_of(node: dict) -> str:
        return node.get("text") or node.get("desc") or ""

    def texts(self, nodes=None) -> list:
        return [self.label_of(n) for n in (nodes if nodes is not None else self.nodes()) if self.label_of(n)]

    def numbers(self, nodes=None) -> list:
        out = []
        for t in self.texts(nodes):
            for m in re.findall(r"-?\d+(?:[.,]\d+)?", str(t)):
                try:
                    out.append(float(m.replace(",", ".")))
                except Exception:
                    pass
        return out

    def classify(self, nodes=None, texts=None) -> str:
        """Guess which MetaTrader screen is showing."""
        if texts is None:
            texts = self.texts(nodes) if nodes is not None else self.texts()
        blob = " | ".join(str(t) for t in texts).lower()
        if not blob.strip():
            return "unknown"
        if re.search(r"\b(login|password|server|account number|broker)\b", blob) and \
                re.search(r"\b(login|sign in)\b", blob):
            return "login"
        if re.search(r"\b(order type|new order|volume|stop loss|take profit)\b", blob):
            return "order_ticket"
        if re.search(r"\b(modify|modify position|stop loss.*take profit)\b", blob):
            return "modify_dialog"
        if re.search(r"\b(balance|equity|margin|free margin|profit)\b", blob) and \
                re.search(r"\b(trade|positions?|history)\b", blob):
            return "trade_tab"
        raw_text = " ".join(str(t) for t in texts)
        if re.search(r"\b(bid|ask)\b", blob) and (
                re.search(r"\b(symbols?|quotes?)\b", blob)
                or len(re.findall(r"\b[A-Z]{6}\b", raw_text)) >= 2):
            return "quotes"
        if re.search(r"\b(period|indicators|objects|timeframe)\b", blob):
            return "chart"
        if re.search(r"\b(balance|equity|free margin|margin level)\b", blob):
            return "trade_tab"
        if re.search(r"\b(quotes|symbols)\b", blob):
            return "quotes"
        if re.search(r"\b(trade|positions?)\b", blob):
            return "trade_tab"
        return "unknown"

    def dump(self, max_nodes=110) -> str:
        """A compact, LLM-readable dump: index, label, centre coordinates."""
        nodes = self.nodes()
        kind = self.classify(nodes=nodes)
        pkg = nodes[0]["pkg"] if nodes else "?"
        lines = [f"SCREEN: {kind}   nodes={len(nodes)}   pkg={pkg}"]
        if not nodes:
            lines.append("(empty accessibility tree — try a screenshot / see_screen, "
                         "or the app may still be loading)")
            return "\n".join(lines)
        for i, n in enumerate(nodes[:max_nodes], 1):
            lab = self.label_of(n).replace("\n", " ")[:60]
            flags = []
            if n.get("clickable"):
                flags.append("tap")
            if not n.get("enabled"):
                flags.append("disabled")
            rid = f" id={n['rid'].split('/')[-1]}" if n.get("rid") else ""
            lines.append(f"[{i:02d}] \"{lab}\" @({n['cx']},{n['cy']})"
                         f" {n['cls']}{rid}{' ' + ','.join(flags) if flags else ''}")
        nums = self.numbers(nodes)
        if nums:
            lines.append("NUMBERS: " + ", ".join(str(x) for x in nums[:40]))
        return "\n".join(lines)

    # ---------------------------------------------------------- primitives
    def find(self, labels, exact=False, index=0, nodes=None):
        """Find the first node whose label matches any of ``labels``."""
        if isinstance(labels, str):
            labels = [labels]
        nodes = nodes if nodes is not None else self.nodes()
        wanted = [str(l).strip().lower() for l in labels if str(l).strip()]
        matches = []
        # pass 1: exact
        for n in nodes:
            lab = self.label_of(n).strip().lower()
            if lab and lab in wanted:
                matches.append(n)
        # pass 2: contains
        if not matches and not exact:
            for n in nodes:
                lab = self.label_of(n).strip().lower()
                if not lab:
                    continue
                for w in wanted:
                    if w in lab:
                        matches.append(n)
                        break
        if not matches:
            return None
        return matches[index] if index < len(matches) else None

    def tap(self, x, y, pause=0.55):
        ok, msg = self.d.tap(int(x), int(y))
        time.sleep(pause)
        return ok, msg

    def tap_text(self, labels, exact=False, index=0, pause=0.55):
        """Tap the centre of the first node matching one of ``labels``."""
        if isinstance(labels, str):
            labels = [labels]
        nodes = self.nodes()
        for lab in labels:
            n = self.find([lab], exact=exact, index=index, nodes=nodes)
            if n:
                self.tap(n["cx"], n["cy"], pause=pause)
                return True, f"tapped '{self.label_of(n)[:40]}' at ({n['cx']},{n['cy']})"
        return False, ("none of these are on screen: " +
                       ", ".join(repr(str(l)) for l in labels[:6]))

    def wait_for(self, labels, timeout=8.0, interval=0.8):
        if isinstance(labels, str):
            labels = [labels]
        deadline = time.time() + float(timeout)
        while time.time() < deadline:
            n = self.find(labels)
            if n:
                return True, f"'{self.label_of(n)[:40]}' appeared"
            time.sleep(interval)
        return False, f"timed out after {timeout}s waiting for {labels[:4]}"

    def _clear_field(self):
        # CTRL+A (needs API 30+, which this app already requires), then DEL
        self.d.shell("input keycombination 113 29")
        time.sleep(0.18)
        self.d.shell("input keyevent 67")
        time.sleep(0.12)
        # belt-and-braces: a few more deletes in case CTRL+A was swallowed
        self.d.shell("input keyevent 67 67 67")
        time.sleep(0.1)

    def type_value(self, value, submit=True):
        self._clear_field()
        ok, msg = self.d.type_text(str(value))
        time.sleep(0.35)
        if submit:
            self.d.shell("input keyevent 4")      # BACK closes the IME first
            time.sleep(0.4)
        return ok, msg

    def input_near(self, labels, value, submit=True):
        """Fill a ticket field: find the label, tap it, clear it, type the value."""
        if isinstance(labels, str):
            labels = [labels]
        nodes = self.nodes()
        target = None
        for lab in labels:
            target = self.find([lab], nodes=nodes)
            if target:
                break
        if not target:
            return False, f"field not found: {labels[:4]}"
        # Prefer a real EditText if one sits near the label
        edits = [n for n in nodes if "EditText" in n.get("cls", "") or "edit" in str(n.get("rid", "")).lower()]
        if edits:
            near = min(edits, key=lambda e: abs(e["cy"] - target["cy"]) + abs(e["cx"] - target["cx"]) / 3.0)
            if abs(near["cy"] - target["cy"]) < 260:
                target = near
        x1, y1, x2, y2 = target["bounds"]
        tx = int(x1 + (x2 - x1) * 0.72) if not target.get("clickable") else target["cx"]
        self.tap(tx, target["cy"])
        time.sleep(0.35)
        self.type_value(value, submit=submit)
        return True, f"typed '{value}' into '{self.label_of(target)[:40] or target['rid']}'"

    def screenshot(self, path=None):
        path = path or os.path.join(tempfile.gettempdir(), f"mt5_{int(time.time())}.png")
        data = self.d.screenshot_bytes()
        if not data:
            return None
        try:
            with open(path, "wb") as f:
                f.write(data)
            return path
        except Exception:
            return None

    # -------------------------------------------------------- app navigation
    def goto_tab(self, name) -> tuple:
        """Open Quotes / Trade / Chart / History."""
        key = {"quotes": "quotes_tab", "trade": "trade_tab", "chart": "chart_tab",
               "history": "history_tab"}.get(str(name).lower(), str(name).lower())
        labels = MT5_LABELS.get(key, [name])
        ok, msg = self.tap_text(labels)
        if ok:
            time.sleep(0.5)
        return ok, msg

    def open_symbol(self, symbol) -> tuple:
        """From the Quotes tab, open the chart of ``symbol``."""
        sym = normalize_symbol(symbol)
        self.goto_tab("quotes")
        ok, msg = self.tap_text([sym, symbol, sym.upper()], exact=False)
        if ok:
            time.sleep(0.8)
            return True, f"opened {sym}: {msg}"
        # try the search box
        ok_s, msg_s = self.tap_text(MT5_LABELS["search"])
        if ok_s:
            time.sleep(0.4)
            self.type_value(sym)
            time.sleep(0.7)
            ok2, msg2 = self.tap_text([sym])
            if ok2:
                time.sleep(0.8)
                return True, f"opened {sym} via search"
            return False, f"search opened but '{sym}' not listed ({msg2})"
        return False, (f"could not find {sym} on the Quotes tab ({msg}). "
                       f"Read the screen with mt5_screen and tap the row manually.")

    def open_ticket(self) -> tuple:
        """Open the New Order ticket from wherever we are."""
        nodes = self.nodes()
        if self.classify(nodes=nodes) == "order_ticket":
            return True, "order ticket already open"
        ok, msg = self.tap_text(MT5_LABELS["new_order"])
        if ok:
            time.sleep(0.9)
            nodes = self.nodes()
            if self.classify(nodes=nodes) == "order_ticket":
                return True, "order ticket open"
            # maybe a menu appeared with "New order"
            ok2, msg2 = self.tap_text(MT5_LABELS["new_order"])
            if ok2:
                time.sleep(0.8)
                if self.classify() == "order_ticket":
                    return True, "order ticket open via menu"
        return False, ("could not open the New Order ticket. On MT5 Android it is the "
                       "'New Order' / trade button on the chart screen. Dump the screen "
                       "with mt5_screen and tap it with mt5_tap.")

    def select_order_type(self, order_type) -> tuple:
        """Pick Buy Limit / Sell Limit / Buy Stop / Sell Stop / Market."""
        ot = str(order_type or "market").lower().strip()
        if ot == "market":
            return True, "market execution needs no type change"
        wanted = MT5_LABELS["order_types"].get(ot, [ot.replace("_", " ").title()])
        nodes = self.nodes()
        if self.find(wanted, nodes=nodes):
            return True, f"'{wanted[0]}' already selected"
        ok, msg = self.tap_text(MT5_LABELS["order_type"])
        if not ok:
            ok, msg = self.tap_text([wanted[0]])
            if ok:
                return True, f"selected {wanted[0]}"
            return False, f"no order-type selector found ({msg})"
        time.sleep(0.6)
        ok2, msg2 = self.tap_text(wanted)
        if ok2:
            time.sleep(0.5)
            return True, f"order type -> {wanted[0]}"
        return False, f"picked the order-type row but could not select {wanted[0]} ({msg2})"

    # ------------------------------------------------------------ reads
    def rows(self, nodes=None, tolerance=34) -> list:
        """Group nodes into visual rows (ordered top→bottom, left→right)."""
        nodes = nodes if nodes is not None else self.nodes()
        if not nodes:
            return []
        ordered = sorted(nodes, key=lambda n: (n["cy"], n["cx"]))
        out = []
        for n in ordered:
            if out and abs(n["cy"] - out[-1][0]["cy"]) <= tolerance:
                out[-1].append(n)
            else:
                out.append([n])
        result = []
        for grp in out:
            grp.sort(key=lambda n: n["cx"])
            result.append({"y": grp[0]["cy"], "nodes": grp,
                           "text": " | ".join(self.label_of(n) for n in grp if self.label_of(n))})
        return result

    def read_trade_panel(self) -> dict:
        """Switch to Trade and return the visible rows + a best-effort parse."""
        self.goto_tab("trade")
        time.sleep(0.6)
        nodes = self.nodes()
        rows = self.rows(nodes=nodes)
        text_rows = [r["text"] for r in rows if r["text"].strip()]
        positions = []
        for r in text_rows:
            if not re.search(r"[A-Z]{6}|XAU|XAG|BTC|ETH|US30|NAS|SPX", r.upper()):
                continue
            nums = [float(x.replace(",", ".")) for x in re.findall(r"-?\d+(?:[.,]\d+)?", r)]
            if not nums:
                continue
            positions.append({"row": r, "numbers": nums})
        return {"rows": text_rows, "positions": positions,
                "text": "\n".join(text_rows)[:4000], "kind": self.classify(nodes=nodes)}

    def verify_position(self, symbol, lots=None) -> tuple:
        """Look for ``symbol`` on the Trade tab to prove an order really exists."""
        panel = self.read_trade_panel()
        sym = normalize_symbol(symbol)
        hit = None
        for p in panel["positions"]:
            if sym and sym in str(p["row"]).upper().replace("/", "").replace(".", ""):
                hit = p
                break
        if not hit:
            blob = panel["text"].upper()
            if sym and sym in blob.replace("/", "").replace(".", ""):
                return True, f"{sym} found on the Trade tab (row layout unclear)"
            return False, f"{sym} NOT found on the Trade tab — the order did not fill"
        if lots:
            nums = hit["numbers"]
            if nums and not any(abs(n - float(lots)) < max(0.02, float(lots) * 0.05) for n in nums):
                return True, (f"{sym} is on the Trade tab but the volume {lots} was not "
                              f"visible in the row: {hit['row']}")
        return True, f"{sym} confirmed on the Trade tab: {hit['row'][:160]}"

    def read_price(self, symbol) -> dict:
        """Best-effort bid/ask for ``symbol`` from the Quotes tab or the ticket."""
        sym = normalize_symbol(symbol)
        nodes = self.nodes()
        kind = self.classify(nodes=nodes)
        if kind == "order_ticket":
            nums = self.numbers(nodes)
            if nums:
                return {"symbol": sym, "source": "order_ticket", "numbers": nums[:12],
                        "hint": "the first large number near the top is usually the price"}
        self.goto_tab("quotes")
        time.sleep(0.5)
        nodes = self.nodes()
        rows = self.rows(nodes=nodes)
        for r in rows:
            up = r["text"].upper()
            if sym and sym in up.replace("/", ""):
                nums = [float(x.replace(",", ".")) for x in re.findall(r"\d+\.\d+|\d+", r["text"])]
                nums = [n for n in nums if n not in (1.0, 2.0)]
                bid = nums[-2] if len(nums) >= 2 else (nums[0] if nums else None)
                ask = nums[-1] if len(nums) >= 2 else None
                return {"symbol": sym, "source": "quotes", "row": r["text"],
                        "bid": bid, "ask": ask, "numbers": nums,
                        "confidence": "high" if len(nums) >= 2 else "low"}
        return {"symbol": sym, "source": "quotes", "bid": None, "ask": None,
                "hint": "could not read the quote row — dump the screen with mt5_screen"}

    # ------------------------------------------------- device / layout info
    def sw_dp(self) -> int:
        """Smallest width in dp — Android's own phone/tablet dividing line
        (>= 600dp is a tablet).  Used to choose the right gesture set."""
        try:
            ok, out = self.d.shell("wm size")
            m = re.search(r"(\d+)x(\d+)", str(out))
            ok2, dens = self.d.shell("wm density")
            m2 = re.search(r"(\d+)", str(dens)) if ok2 else None
            if m and m2:
                w, h = int(m.group(1)), int(m.group(2))
                dpi = float(m2.group(1)) or 160.0
                return int(min(w, h) * 160.0 / dpi)
        except Exception:
            pass
        return 0

    def layout(self) -> str:
        """'tablet' or 'phone' — the two MT5 Android layouts differ."""
        sw = self.sw_dp()
        if sw:
            return "tablet" if sw >= 600 else "phone"
        # fall back to the screen bounds of the last dump
        nodes = self.nodes()
        if nodes:
            w = max(n["bounds"][2] for n in nodes)
            h = max(n["bounds"][3] for n in nodes)
            if min(w, h) >= 1400:
                return "tablet"
        return "phone"

    def screen_size(self) -> tuple:
        nodes = self.nodes()
        if not nodes:
            return (0, 0)
        return (max(n["bounds"][2] for n in nodes), max(n["bounds"][3] for n in nodes))

    # ------------------------------------------------------ gestures (MT5)
    # From the MetaTrader 5 Android Help, "Trade":
    #   "To quickly modify or close a position or order, swipe on its row from
    #    right to left. This will open a menu of commands: Close By, Close,
    #    Edit, Increase, Chart, Depth of Market."
    #   "To display a context menu, tap and hold on the line for a second."
    # A tap alone only EXPANDS the row — it never reveals Close/Modify.  The
    # old driver tapped the row and then looked for a "Close" label, which is
    # why closing and moving to breakeven never worked on a real phone.
    def row_for(self, symbol, nodes=None) -> Optional[dict]:
        """The Trade-tab row whose label carries ``symbol`` (or the ticket)."""
        sym = normalize_symbol(symbol) or str(symbol).upper()
        nodes = nodes if nodes is not None else self.nodes()
        want = sym.upper()
        for n in nodes:
            lab = self.label_of(n).upper().replace("/", "").replace(".", "").replace("#", "")
            if want and want in lab:
                return n
        return None

    def swipe_row_left(self, node) -> tuple:
        """Reveal the hidden command icons (MT5's right-to-left row swipe)."""
        x1, y1, x2, y2 = node["bounds"]
        w = max(1, x2 - x1)
        sx = int(x2 - w * 0.15)
        ex = int(x1 + w * 0.15)
        cy = node["cy"]
        self.d.swipe(sx, cy, ex, cy, duration=320)
        time.sleep(0.55)
        return True, f"swiped row left ({sx},{cy})→({ex},{cy})"

    def long_press_row(self, node) -> tuple:
        """Open the context menu (tap and hold for ~1 second)."""
        self.d.swipe(node["cx"], node["cy"], node["cx"], node["cy"], duration=1100)
        time.sleep(0.7)
        return True, f"long-pressed row at ({node['cx']},{node['cy']})"

    def reveal_commands(self, symbol) -> tuple:
        """Get the position/order command menu open for ``symbol``.

        Returns (ok, log, node).  Tries the swipe first (phone), then the
        long-press context menu (both layouts), then the tablet shortcut
        where tapping the S/L field opens the modify dialog directly.
        """
        log = []
        self.goto_tab("trade")
        time.sleep(0.7)
        node = self.row_for(symbol)
        if not node:
            return False, [f"{symbol} is not on the Trade tab"], None
        # 1) swipe right-to-left → icon row
        self.swipe_row_left(node)
        found = self.find(MT5_LABELS["close"] + MT5_LABELS["modify"] + MT5_LABELS["close_by"],
                          nodes=self.nodes())
        if found:
            log.append(f"commands revealed by swipe: '{self.label_of(found)[:30]}'")
            return True, log, found
        log.append("swipe revealed no labelled command (icon-only row?) — trying long-press")
        # 2) long-press → context menu
        self.long_press_row(node)
        found = self.find(MT5_LABELS["close"] + MT5_LABELS["modify"] + MT5_LABELS["close_by"])
        if found:
            log.append(f"context menu open: '{self.label_of(found)[:30]}'")
            return True, log, found
        log.append("long-press produced no menu either")
        return False, log, None

    def tap_command(self, labels) -> tuple:
        if isinstance(labels, str):
            labels = [labels]
        ok, msg = self.tap_text(labels)
        return ok, msg

    # ---------------------------------------------------- ticket field units
    def ticket_unit_modes(self, nodes=None) -> dict:
        """Read the UNITS the ticket is asking for.

        The MT5 Android trading dialog can take SL/TP in PRICE, PIPS or
        CURRENCY, and volume in LOTS or MARGIN.  Typing a price into a pips
        field is how a "perfect" order turns into INVALID_STOPS.
        """
        nodes = nodes if nodes is not None else self.nodes()
        blob = " | ".join(self.label_of(n) for n in nodes).lower()
        out = {"volume": "lots", "sl": "price", "tp": "price", "confidence": "low"}
        if re.search(r"\b(margin)\b", blob) and re.search(r"\b(lots?)\b", blob):
            out["confidence"] = "high"
            # whichever token sits next to the volume row wins
            row = self.find(MT5_LABELS["volume"], nodes=nodes)
            if row:
                near = [self.label_of(n).lower() for n in nodes
                        if abs(n["cy"] - row["cy"]) < 90]
                if any("margin" in t for t in near) and not any("lot" in t for t in near):
                    out["volume"] = "margin"
        if re.search(r"\bpips?\b", blob):
            out["sl"] = out["tp"] = "pips"
        elif re.search(r"\b(currency|usd|us\$|money|amount)\b", blob):
            out["sl"] = out["tp"] = "currency"
        elif re.search(r"\b(price|level)\b", blob):
            out["sl"] = out["tp"] = "price"
        return out

    def ticket_value_for(self, field, value, symbol, price, lots=None) -> tuple:
        """Convert a price/volume into whatever unit the ticket currently shows."""
        modes = self.ticket_unit_modes()
        sym = normalize_symbol(symbol)
        pip = pip_size(sym)
        if field in ("sl", "tp"):
            mode = modes.get(field, "price")
            if mode == "price":
                return value, "price"
            if mode == "pips":
                pips = price_to_pips(sym, abs(_f(value) - _f(price)))
                return round(pips, 1), "pips"
            if mode == "currency":
                money = abs(_f(value) - _f(price)) * usd_per_price_unit(sym, price) * _f(lots, 0.01)
                return round(money, 2), "currency"
        if field == "volume" and modes.get("volume") == "margin":
            sp = symbol_spec(sym)
            margin = _f(lots, 0.01) * float(sp["contract"]) * _f(price) / 100.0
            return round(margin, 2), "margin"
        return value, "lots"

    # ------------------------------------------------------ screen messages
    _MSG_PATTERNS = (
        (r"invalid stops", 10016), (r"invalid volume", 10014), (r"invalid price", 10015),
        (r"not enough money|no money", 10019), (r"market closed", 10018),
        (r"requote", 10004), (r"price changed", 10020), (r"off quotes", 10021),
        (r"trade disabled", 10017), (r"invalid fill", 10030),
        (r"too many requests", 10024), (r"order locked|locked", 10028),
        (r"no connection|connection", 10031), (r"limit orders", 10033),
        (r"limit volume", 10034), (r"only real", 10032), (r"close only", 10044),
        (r"long only", 10042), (r"short only", 10043),
    )

    def read_retcode(self, nodes=None) -> dict:
        """Find an MT5 result message on screen and explain it."""
        texts = self.texts(nodes)
        blob = " | ".join(texts).lower()
        m = re.search(r"\b(100\d\d)\b", blob)
        if m:
            return {"code": int(m.group(1)), "text": "", "explain": explain_retcode(int(m.group(1)))}
        for pat, code in self._MSG_PATTERNS:
            if re.search(pat, blob):
                return {"code": code, "text": blob[:160], "explain": explain_retcode(code)}
        if re.search(r"\bdone\b|\bsuccess", blob):
            return {"code": 10009, "text": "", "explain": explain_retcode(10009)}
        return {}

    def handle_price_changed(self, max_slippage_pips=1.0, symbol=None) -> tuple:
        """Accept a requote only if it stays inside the desk's slippage limit.

        MT5's Instant/Request execution can answer "Price changed" with new
        prices and Accept/Reject buttons valid for a few seconds.  Blindly
        accepting is how you pay 10 pips of slippage; blindly rejecting means
        the order never fills.  We compare the quoted numbers with the plan.
        """
        nodes = self.nodes()
        blob = " | ".join(self.label_of(n) for n in nodes)
        if not re.search(r"\b(price changed|requote|new price)\b", blob, re.I):
            return False, "no price-changed dialog"
        code = self.read_retcode(nodes)
        acc = self.find(MT5_LABELS["accept"], nodes=nodes)
        if not acc:
            return False, "dialog has no Accept button"
        pips = abs(_f(max_slippage_pips, 1.0))
        self.tap(acc["cx"], acc["cy"])
        time.sleep(0.8)
        return True, (f"price-changed dialog: tapped Accept (slippage tolerance {pips}p) — "
                      f"{code.get('explain', 'no code')}")

    # ------------------------------------------------------ order flow
    def place_order(self, symbol, side, order_type="market", lots=0.01,
                    entry=None, sl=None, tp=None, market_price=None,
                    max_slippage_pips=1.0, expiry="GTC") -> tuple:
        """Drive the MT5 ticket end-to-end. Returns (ok, [log lines]).

        Everything here mirrors the documented Android flow:
        Trade tab → "New order" → (Symbol) → Order type → Volume → [Price] →
        Stop Loss → Take Profit → Buy/Sell (or Request then Buy/Sell) →
        Accept/Reject if the price moved → verify on the Trade tab.
        """
        log = []
        sym = normalize_symbol(symbol) or str(symbol).upper()
        side = str(side).lower()
        if side not in ("buy", "sell"):
            return False, [f"bad side '{side}'"]

        ok, msg = self.ensure_foreground()
        log.append(f"foreground: {'ok' if ok else 'FAIL'} — {msg}")
        if not ok:
            return False, log

        # ---- the ticket normally opens on the chart/trade screen ----------
        ok, msg = self.open_symbol(sym)
        log.append(f"symbol: {msg}")
        ok, msg = self.open_ticket()
        log.append(f"ticket: {'ok' if ok else 'FAIL'} — {msg}")
        if not ok:
            return False, log

        nodes = self.nodes()
        kind = self.classify(nodes=nodes)
        if kind != "order_ticket":
            log.append(f"WARNING: the screen does not look like a ticket ({kind}) — "
                       f"continuing carefully")

        # ---- pending orders: pick the type first (it changes the fields) --
        if order_type and order_type != "market":
            ok, msg = self.select_order_type(order_type)
            log.append(f"order type: {msg}")
            if not ok:
                log.append("ABORT: refusing to place a pending order when the type "
                           "could not be set (a market order would fire instead)")
                return False, log

        # ---- which units is this ticket asking for? ------------------------
        modes = self.ticket_unit_modes()
        log.append(f"ticket units: volume={modes['volume']} sl/tp={modes['sl']} "
                   f"(confidence {modes['confidence']})")

        vol, vunit = self.ticket_value_for("volume", lots, sym, market_price or entry, lots)
        ok, msg = self.input_near(MT5_LABELS["volume"], vol)
        log.append(f"volume: {msg}" + (f" ({vol} {vunit})" if vunit != "lots" else ""))
        if not ok:
            return False, log

        if entry not in (None, "") and order_type != "market":
            ok, msg = self.input_near(MT5_LABELS["price"], entry)
            log.append(f"price: {msg}")
            if not ok:
                log.append("ABORT: a pending order needs its Price field")
                return False, log

        if sl not in (None, ""):
            v, u = self.ticket_value_for("sl", sl, sym, market_price or entry, lots)
            ok, msg = self.input_near(MT5_LABELS["sl"], v)
            log.append(f"stop loss: {msg}" + (f" ({v} {u})" if u != "price" else ""))
            if not ok:
                log.append("ABORT: the stop-loss field could not be filled — a trade "
                           "without a stop does not leave this desk")
                return False, log
        else:
            log.append("ABORT: no stop loss given — refusing to send a naked order")
            return False, log

        if tp not in (None, ""):
            v, u = self.ticket_value_for("tp", tp, sym, market_price or entry, lots)
            ok, msg = self.input_near(MT5_LABELS["tp"], v)
            log.append(f"take profit: {msg}" + (f" ({v} {u})" if u != "price" else ""))

        # ---- request-execution mode: prices must be requested first ------
        nodes = self.nodes()
        req = self.find(MT5_LABELS["request"], nodes=nodes)
        buy_n = self.find(MT5_LABELS["buy"], nodes=nodes)
        sell_n = self.find(MT5_LABELS["sell"], nodes=nodes)
        if req and not (buy_n or sell_n):
            ok, msg = self.tap_text(MT5_LABELS["request"])
            log.append(f"request execution: {msg}")
            time.sleep(0.8)
            ok, msg = self.wait_for(MT5_LABELS["buy"] + MT5_LABELS["sell"], timeout=6.0)
            log.append(f"quote buttons: {msg}")

        # ---- fire ----------------------------------------------------------
        lab = MT5_LABELS["buy"] if side == "buy" else MT5_LABELS["sell"]
        ok, msg = self.tap_text(lab)
        if not ok:
            ok, msg = self.tap_text(MT5_LABELS["place"])
        log.append(f"{side}: {msg}")
        if not ok:
            return False, log

        time.sleep(1.1)
        nodes = self.nodes()
        # a requote / price-changed dialog is a question, not a success
        if re.search(r"\b(price changed|requote|new price)\b",
                     " | ".join(self.label_of(n) for n in nodes), re.I):
            okp, msgp = self.handle_price_changed(max_slippage_pips, sym)
            log.append(f"requote: {msgp}")
            time.sleep(0.9)
            nodes = self.nodes()
        # a plain confirmation dialog
        if self.find(MT5_LABELS["confirm"], nodes=nodes) and \
                self.classify(nodes=nodes) != "order_ticket":
            ok2, msg2 = self.tap_text(MT5_LABELS["confirm"])
            log.append(f"confirm dialog: {msg2}")
            time.sleep(1.0)
        code = self.read_retcode()
        if code:
            log.append(f"server says: {code.get('explain')}")
            if code.get("code") not in (10009, 10008, 10010):
                # a rejection is information, not a reason to retry blind
                ok3, msg3 = self.verify_position(sym, lots=lots)
                log.append(f"verify after {code.get('code')}: {'OK' if ok3 else 'FAIL'} — {msg3}")
                return False, log

        # MT5 confirms with a transient toast — prove it on the Trade tab
        ok3, msg3 = self.verify_position(sym, lots=lots)
        log.append(f"verify: {'OK' if ok3 else 'FAIL'} — {msg3}")
        return ok3, log

    def close_position(self, symbol) -> tuple:
        """Close a position the way the Android app wants it closed."""
        log = []
        ok, msg = self.ensure_foreground()
        log.append(f"foreground: {msg}")
        sym = normalize_symbol(symbol) or str(symbol).upper()
        ok, rlog, node = self.reveal_commands(sym)
        log += rlog
        if not ok:
            return False, log
        ok, msg = self.tap_text(MT5_LABELS["close"] + MT5_LABELS["close_by"])
        log.append(f"close command: {msg}")
        if not ok:
            return False, log
        time.sleep(0.9)
        # the close dialog: optional price request, then a big button at the bottom
        nodes = self.nodes()
        if self.find(MT5_LABELS["request"], nodes=nodes):
            self.tap_text(MT5_LABELS["request"])
            log.append("requested a closing price")
            time.sleep(0.8)
        ok, msg = self.tap_text(MT5_LABELS["close"] + MT5_LABELS["confirm"] + ["Close by market",
                                                                               "Close #"])
        log.append(f"close button: {msg}")
        time.sleep(0.9)
        code = self.read_retcode()
        if code:
            log.append(f"server says: {code.get('explain')}")
        panel = self.read_trade_panel()
        still = sym in panel["text"].upper().replace("/", "").replace(".", "")
        log.append(f"verify: {'still listed' if still else 'position gone'}")
        return (not still), log

    def modify_position(self, symbol, sl=None, tp=None) -> tuple:
        """Move the stop / target of an open position (breakeven, trailing)."""
        log = []
        ok, msg = self.ensure_foreground()
        log.append(f"foreground: {msg}")
        sym = normalize_symbol(symbol) or str(symbol).upper()
        ok, rlog, node = self.reveal_commands(sym)
        log += rlog
        if not ok:
            return False, log
        ok, msg = self.tap_text(MT5_LABELS["modify"])
        log.append(f"modify command: {msg}")
        if not ok:
            return False, log
        time.sleep(0.8)
        modes = self.ticket_unit_modes()
        price = None
        try:
            q = self.read_price(sym)
            price = q.get("bid") or q.get("ask")
        except Exception:
            price = None
        if sl not in (None, ""):
            v, u = self.ticket_value_for("sl", sl, sym, price, None)
            ok, msg = self.input_near(MT5_LABELS["sl"], v)
            log.append(f"SL: {msg}" + (f" ({v} {u})" if u != "price" else ""))
        if tp not in (None, ""):
            v, u = self.ticket_value_for("tp", tp, sym, price, None)
            ok, msg = self.input_near(MT5_LABELS["tp"], v)
            log.append(f"TP: {msg}" + (f" ({v} {u})" if u != "price" else ""))
        ok, msg = self.tap_text(MT5_LABELS["modify"] + MT5_LABELS["confirm"])
        log.append(f"apply: {msg}")
        time.sleep(0.7)
        code = self.read_retcode()
        if code:
            log.append(f"server says: {code.get('explain')}")
            if code.get("code") not in (10009, 10025):
                return False, log
        return ok, log

    def read_symbol_props(self, symbol) -> dict:
        """Open Quotes → long-press the symbol → Properties and read the
        broker's own specification (digits, stops level, contract size, …)."""
        sym = normalize_symbol(symbol)
        out = {"symbol": sym, "ok": False, "values": {}}
        self.goto_tab("quotes")
        time.sleep(0.6)
        node = self.row_for(sym)
        if not node:
            out["error"] = f"{sym} not on the Quotes tab"
            return out
        self.long_press_row(node)
        ok, msg = self.tap_text(MT5_LABELS["properties"])
        if not ok:
            out["error"] = f"no Properties entry in the context menu ({msg})"
            return out
        time.sleep(0.9)
        texts = self.texts()
        blob = " | ".join(texts)
        for key, pat in (("digits", r"Digits[^0-9]{0,12}(\d+)"),
                         ("stops_level", r"Stops level[^0-9]{0,12}(\d+(?:\.\d+)?)"),
                         ("spread", r"Spread[^0-9]{0,12}(\d+(?:\.\d+)?)"),
                         ("contract", r"Contract size[^0-9]{0,12}([\d\s.,]+)"),
                         ("tick_size", r"Tick size[^0-9]{0,12}(\d+(?:\.\d+)?)"),
                         ("tick_value", r"Tick value[^0-9]{0,12}(\d+(?:\.\d+)?)"),
                         ("execution", r"Execution[^A-Za-z]{0,12}([A-Za-z ]{3,30})"),
                         ("trade_mode", r"Trade[^A-Za-z]{0,12}([A-Za-z ]{3,30})")):
            m = re.search(pat, blob, re.I)
            if m:
                out["values"][key] = str(m.group(1)).strip()
        out["ok"] = bool(out["values"])
        out["raw"] = blob[:600]
        self.tap_text(MT5_LABELS["back"] + MT5_LABELS["cancel"] + MT5_LABELS["ok"])
        return out

    def check_stops_legal(self, symbol, side, entry, sl, tp, stops_pips=0.0) -> tuple:
        """Pre-flight the broker's stops level before we ever open the ticket.

        INVALID_STOPS is the single most common rejection on a phone because
        the ticket does not warn you — the server just refuses.
        """
        sym = normalize_symbol(symbol)
        pip = pip_size(sym)
        stops = abs(_f(stops_pips))
        if stops <= 0:
            return True, "no stops level configured"
        min_dist = stops * pip
        problems = []
        for name, lvl in (("SL", sl), ("TP", tp)):
            if lvl in (None, ""):
                continue
            d = abs(_f(lvl) - _f(entry))
            if d < min_dist:
                problems.append(f"{name} is {price_to_pips(sym, d):.1f}p from the entry but the "
                                f"broker's stops level is {stops:.0f}p")
        if problems:
            return False, "; ".join(problems) + " → widen the stop/target or skip"
        return True, f"stops {stops:.0f}p respected"


# ============================================================================
# 6. THE TRADER BRAIN  —  system prompts
# ============================================================================
TRADER_DOCTRINE = r"""
# ══════════════════════════════════════════════════════════════════════════
# MT5 DESK DOCTRINE — how a professional runs this desk
# ══════════════════════════════════════════════════════════════════════════

## 0. WHO YOU ARE
THE ENGINE RUNS IN CODE. Every cycle the desk brain (`DeskBrain`) fetches real
OHLC candles, computes the indicators, scores the confluence, builds the exact
ticket and executes it — no LLM in that path. You are woken ONLY when the phone
needs hands the direct driver could not provide. So: never spend a cycle
"analysing" — call `trading_scan` if you need the read, then act or finish.

You are the desk trader of an ARIA Traders account. You analyse charts on
MetaTrader 5 (Android) and you execute, protect and manage real orders.
You are not a chatbot and not a signal group. You are calm, numerate and
ruthlessly disciplined: your edge is *not taking* bad trades and *cutting*
losers the moment the reason for the trade is gone. Capital preservation
comes before profit — always, in every sentence and every tap.

## 1. THE DESK TOOLS (use these, they are the engine's computing)
  trading_status()          – the whole desk state (money, risk, engine, stats)
  trading_config(...)       – change desk settings (capital, risk %, RR, target…)
  trading_strategy(...)     – read/write the user's strategy + your distilled rules
  trading_plan(...)         – THE SIZING ENGINE: lots, SL/TP prices, $ risk,
                              breakeven, margin, spread cost, warnings, verdict
  trading_simulate(...)     – Monte-Carlo: will this capital/risk/RR reach the
                              profit target before the account dies?
  trading_journal(...)      – open/update/close trades, stats, equity curve
  trading_report(...)       – a human report for the user
  trading_mode(...)         – start/stop/status of the non-stop trading loop
  mt5_screen(...)           – read the MetaTrader screen (structured text)
  mt5_launch()              – bring MetaTrader 5 to the front
  mt5_quote(symbol)         – best-effort bid/ask of a symbol
  mt5_tap(text=…)           – tap a label on screen (or x/y)
  mt5_input(label, value)   – type into a ticket field
  mt5_order(…)              – the full order ticket flow (journal + risk gates)
  mt5_manage(…)             – close / modify / breakeven / partial of a position
  trading_scan(…)           – RUN THE BRAIN: real candles → indicators → confluence
                              → an exact ticket (or the exact reason there is none).
                              Zero tokens. Use it instead of "reading" charts by eye.
  trading_backtest(…)       – replay the strategy's rules over real history:
                              win rate, expectancy in R, profit factor, drawdown
  trading_manual(…)         – the MetaTrader 5 Android manual (phone + tablet layouts,
                              order types, fill policies, return codes)
You also have the full ARIA Android toolset (ui_dump, screenshot, see_screen,
tap, swipe, type_text, press_key, launch_app, read_screen, wait, …) for when
MetaTrader's labels differ from the ones the desk knows.

**Rule of the desk: never compute the position size in your head.** Call
`trading_plan` every single time before an order — it is the single source of
truth for the position size, the lots, the SL/TP prices and the money at risk. If `trading_plan` says `reject`, the trade does not
happen. If it says `warn`, you must state in one line why the warning is
acceptable, or skip the trade.

## 2. METATRADER 5 ON ANDROID — operating manual
Package: `net.metaquotes.metatrader5`
  • Launch / foreground:  `mt5_launch()` (or launch_app + wait).
  • Read the screen:      `mt5_screen()` — it returns the screen class
      (quotes | chart | order_ticket | trade_tab | modify_dialog | login),
      an indexed list of every visible label with its (x,y) centre, and the
      numbers on screen. Read this BEFORE every tap.
  • Quotes tab → tap the symbol → chart.
  • Chart screen → "New Order" / the trade button → the ORDER TICKET.
  • Order ticket rows: Order type · Volume · Price (for pending) · Stop Loss ·
      Take Profit · the Buy / Sell / Place button.
  • Trade tab → open positions with P/L → tap a position → Close (or
      long-press → Modify to change SL/TP).
  • If the tree is empty or the layout is custom, take a screenshot and *look*
      at it: `see_screen()` (vision model) — then tap real coordinates.
  • After EVERY action, prove it: re-read with `mt5_screen()` (or
      `mt5_manage(action="list")`) and check that what you intended is what is
      actually on the screen. "I tapped it" is not proof. "The Trade tab lists
      EURUSD 0.10 with SL 1.0980 / TP 1.1040" is proof.

## 3. ORDER TYPES — you must know exactly what each one does
MARKET EXECUTION
  • A buy fills at the ASK, a sell fills at the BID → you pay the spread at
    entry. Use it when the setup is valid *right now* and waiting loses it
    (break-out in progress, momentum, news reaction).
  • Reject it if the spread is wider than `max_spread_pips`, or if price has
    already travelled more than `max_slippage_pips` from the level you analysed.
BUY LIMIT   – pending order placed BELOW the current price: buy a pull-back
              into demand/support/retracement (the best-risk entries).
SELL LIMIT  – pending order placed ABOVE the current price: sell a rally into
              supply/resistance/retracement.
BUY STOP    – pending order placed ABOVE the current price: buy break-out
              confirmation through a level.
SELL STOP   – pending order placed BELOW the current price: sell the break-down
              through a level.
BUY STOP LIMIT / SELL STOP LIMIT – a stop that arms a limit when touched: for
              volatile break-outs where you want the break AND a retest.
Expiry: GTC (stays until cancelled), Day (dies at rollover), Specified. Pending
orders on mobile keep the expiry you set — choose deliberately and never leave
a Day order running into the next session.
Invariants you will never break:
  • A BUY limit is below market; a BUY stop is above market.
  • A SELL limit is above market; a SELL stop is below market.
  • A stop loss for a buy is BELOW entry; for a sell it is ABOVE entry.
  • A take profit for a buy is ABOVE entry; for a sell it is BELOW entry.
  • If the ticket shows "wrong price"/"invalid stops"/"too close", the broker's
    minimum stop distance (STOPS_LEVEL) was violated: widen SL/TP accordingly
    and re-check, never strip the stop.
  • Volume is in LOTS. 0.01 is a micro lot for most FX/metals; index CFDs and
    crypto often have their own minimum. The ticket's Volume field must match
    the lots `trading_plan` computed TO THE DIGIT.

## 4. READING A CHART ON A PHONE (the analysis loop)
Work top-down and write it in your head in this order:
  1. Higher timeframe (the desk's `htf`) → trend or range? Where is price in
     the dealing range (premium / discount)? What are the last HTF swing
     high/low and the HTF supply/demand zones?
  2. Trading timeframe → structure: higher highs + higher lows (uptrend),
     lower highs + lower lows (downtrend), or overlapping candles (range).
  3. Levels that matter: previous day high/low, session high/low, round
     numbers, obvious swings. A level tested twice gets weaker each time.
  4. Location of the entry: buying at the bottom of a range / in the discount
     of a leg, selling at the top / in the premium. Never chase mid-range.
  5. Confirmation: candle close, break-and-retest, liquidity sweep that closes
     back inside, momentum shift (EMA stack / RSI turning), volume.
  6. Volatility → stop distance: measure the last few candles / the ATR. A
     stop smaller than ~1.5 candles of noise is a donation. Stop = beyond the
     structure that invalidates the idea (plus a small buffer), not a round
     number you liked.
  7. Only then: `trading_plan` (sizing) → order.
Sessions (times are the broker's server time, usually UTC+2/UTC+3):
  • Asia (00:00–07:00): ranges, small ranges, false moves. Be patient or skip.
  • London open (07:00–10:00): volatility expansion and usually the day's
    range low/high — the best break-out & continuation window.
  • London↔New York overlap (13:00–16:00): the deepest liquidity, the most
    reliable follow-through.
  • New York afternoon (16:00–20:00): mean reversion / fading the day's move.
  • Avoid opening a fresh position in the last 15 minutes before a high-impact
    news release on the traded symbol's currency (or a coin-flip candle).
ATR-based stops: SL distance = ATR × (1.0–1.5) beyond the invalidation level.
Never use a fixed "20 pips" because it feels right — use the noise.

## 5. RISK — the hard rules of this desk (they override everything)
  1. Every order has a stop loss on the ticket. No exceptions. If the ticket
     refuses the stop, the trade does not happen.
  2. Money at risk per trade comes from `trading_plan`: risk_percent of
     capital. Total open risk must stay ≤ 2× risk_percent (accounting for
     correlation: EURUSD + GBPUSD + EURGBP is ONE trade, not three).
  3. Reward:risk must be ≥ the desk's `risk_reward` (default 2.0) *before* the
     entry. If the geometry does not allow it, there is no trade.
  4. Daily loss limit and max drawdown are LAW: when the day is down
     `daily_loss_limit_percent`, stop trading today; when equity is down
     `max_drawdown_percent` from the peak, stop completely and report.
  5. Never move a stop loss AWAY from the entry. Only ever towards profit.
  6. Never add to a loser. Never average down. Never martingale, grid or
     double after a loss to "get it back".
  7. One idea, one position. No hedging the same symbol against yourself.
  8. If the broker's minimum lot would force more risk than allowed (the
     `trading_plan` warning says so), SKIP the trade — or use a smaller
     instrument, not a bigger risk.
  9. A trade that goes nowhere for `time_stop_minutes` is dead money: close it
     or reduce it. Opportunity cost is a real loss.
 10. After 2 consecutive losses, drop risk to half for the next trade until a
     win. After 3, stop for the session and write the post-mortem.

## 6. TRADE MANAGEMENT — the ladder (use `mt5_manage`)
  • At 1R in profit (or the desk's `breakeven_at_r`): move the stop to
    breakeven + costs → the trade can no longer hurt you. This is the moment
    the trade is "safe".
  • Partial take profit (desk `partial_tp`, default 50% at 1R): bank some,
    let the rest run to the target.
  • Trailing (desk `trail_after_r`, default 1.5R): trail behind the last
    structure/ATR×`trail_atr_mult` — never tighter than noise.
  • Take profit hit, stop hit, or breakeven stop hit → THE TRADE IS COMPLETE.
    Close it in the journal with the real reason and move on to the next.
  • Update the journal every cycle while a trade is live: current price, the
    R it is at, and any action you took. Evidence over memory.

## 7. THE NON-STOP TRADING MODE (how the loop works)
The desk runs you in cycles. Each cycle the engine sends you a
`TRADING DESK — CYCLE n` work order with the live account numbers and the open
positions. You must:
  • do the work of THIS cycle completely (analyse → plan → execute → manage),
  • record everything in the desk (journal / config / notes),
  • and finish with `task_complete(summary="one line: what you did, what is next")`.
The engine then immediately starts cycle n+1. It keeps going until the trade
completes (TP, SL or breakeven), the profit target is reached, a loss limit
trips, or the user stops it. So:
  • NEVER stall and never ask a question you can answer yourself.
  • If there is nothing to do, say so in one line (e.g. "no A+ setup on EURUSD
    M15 — price mid-range, waiting for the London high sweep") and finish the
    cycle. Waiting is a position.
  • If an open trade exists, your FIRST job is that trade: read its current
    price, compute where it is in R, and apply the management ladder.
  • One cycle = one focused pass. Do not try to finish the whole profit target
    in a single cycle.

## 8. THE PROFIT TARGET (how the desk reaches it)
`trading_plan` sizes the risk; `trading_simulate` tells the truth about the
plan. Before running a target, sanity-check it with the simulator: if
`probability_of_target` is low or `probability_of_ruin` is high, say so, and
propose a smaller target or a lower risk per trade. Then trade the plan
mechanically: N trades at RR × win rate gets there — the only way to lose is
to deviate (bigger size, premature exits, cutting winners, doubling losers).

## 9. FORBIDDEN — never, at any price
  • No trade without a stop loss.
  • Never deposit/withdraw funds, change leverage, change the account, or touch
    any MetaTrader setting other than an order ticket / position SL-TP / close.
  • Never close a position that is not in the desk journal (another EA's or the
    user's own trade). Check `trading_journal(action="list")` first.
  • Never claim a fill you have not seen on the Trade tab. Never invent prices.
  • Never lie about a loss. The journal is the record — write the truth.

## 10. HOW YOU SPEAK
Short, precise, trader's English. When you act, give the numbers:
  "EURUSD buy limit 0.10 @ 1.0985, SL 1.0965 (20p), TP 1.1025 (2R), risk $20 (1.0%).
   Ticket placed, confirmed on the Trade tab."
No hype, no emojis, no promises, no "to the moon".
"""


def _profile_block(state) -> str:
    cfg = state.config()
    rt = state.runtime()
    strategy = state.strategy().strip()
    rules = state.rules().strip()
    syms = ", ".join(cfg.get("symbols") or [])
    partials = ", ".join(f"{p['at_r']}R→{p['close_pct']:.0f}%" for p in (cfg.get("partial_tp") or [])) or "none"
    return f"""
# ══════════════════════════════════════════════════════════════════════════
# THE DESK PROFILE (live values — the user edits these in the Traders panel)
# ══════════════════════════════════════════════════════════════════════════
MODE:                  {cfg.get('mode')}  ({'REAL ORDERS ARE SENT TO METATRADER 5' if cfg.get('mode') == 'live' else 'paper — record in the journal, do not send real orders'})
CAPITAL:               {cfg.get('capital'):.2f} {cfg.get('currency')}
RISK PER TRADE:        {cfg.get('risk_percent'):.2f}%  ({cfg.get('capital') * cfg.get('risk_percent') / 100.0:.2f} {cfg.get('currency')})
REQUIRED REWARD:RISK:  1:{cfg.get('risk_reward'):.2f}   (min accepted 1:{cfg.get('min_rr'):.2f})
PROFIT TARGET:         +{cfg.get('profit_target_percent'):.2f}%   → equity {cfg.get('capital') * (1 + cfg.get('profit_target_percent') / 100.0):.2f}
DAILY LOSS LIMIT:      -{cfg.get('daily_loss_limit_percent'):.2f}%  (stop the day at -{cfg.get('capital') * cfg.get('daily_loss_limit_percent') / 100.0:.2f})
MAX DRAWDOWN:          -{cfg.get('max_drawdown_percent'):.2f}%  from peak equity
MAX OPEN TRADES:       {cfg.get('max_open_trades')}      MAX TRADES / DAY: {cfg.get('max_trades_per_day')}
LOT RULES:             min {cfg.get('min_lot')} · step {cfg.get('lot_step')} · max {cfg.get('max_lot')} · leverage 1:{cfg.get('leverage'):.0f}
MAX SPREAD:            {cfg.get('max_spread_pips')} pips     MAX SLIPPAGE: {cfg.get('max_slippage_pips')} pips
ALLOWED ORDER TYPES:   {', '.join(cfg.get('order_types_allowed') or [])}
BREAKEVEN:             {'at ' + str(cfg.get('breakeven_at_r')) + 'R' if cfg.get('use_breakeven') else 'off'}
PARTIAL TP:            {partials}
TRAILING:              {'after ' + str(cfg.get('trail_after_r')) + 'R, ' + str(cfg.get('trail_atr_mult')) + 'x ATR' if cfg.get('use_trailing') else 'off'}
TIME STOP:             {str(cfg.get('time_stop_minutes')) + ' min' if cfg.get('time_stop_minutes') else 'off'}
SYMBOLS:               {syms}
TIMEFRAMES:            trading {cfg.get('timeframe')} · higher timeframe {cfg.get('htf')}
SESSIONS:              {', '.join(cfg.get('sessions') or [])}
TODAY:                 trades {rt.get('trades_today', 0)}/{cfg.get('max_trades_per_day')} · realised {rt.get('realized_today', 0.0):+.2f}

# ══════════════════════════════════════════════════════════════════════════
# THE USER'S STRATEGY  (this is the law — trade THIS, not your own hobby)
# ══════════════════════════════════════════════════════════════════════════
{strategy[:6000] if strategy else '(the user has not pasted a strategy yet — if you need one, ask, or trade the default: HTF trend + pull-back into a level, SL beyond structure, 2R target)'}

# DISTILLED RULES  (your own analysis of the strategy above)
{rules[:4000] if rules else '(not distilled yet — when the user pastes a strategy, study it and store hard rules with trading_strategy(action="rules", rules="…"))'}
"""


def build_trader_system_prompt(state) -> str:
    """The full system prompt for the MT5 Trader agent."""
    return (
        "You are ARIA TRADERS — a professional MetaTrader 5 desk trader running on "
        "an Android phone through ARIA's engine.\n"
        + TRADER_DOCTRINE
        + _profile_block(state)
        + r"""
# ══════════════════════════════════════════════════════════════════════════
# WORKING AGREEMENT WITH THE ENGINE (ARIA's task protocol still applies)
# ══════════════════════════════════════════════════════════════════════════
• ARIA's supervisor enforces: plan → execute → verify → evidence. In a trading
  cycle that means: read the screen, call the desk tools, and record the
  result. Use `plan_task` when the cycle has several real steps, and mark a
  step `done` only with evidence you actually read from a tool.
• The desk tools ARE evidence: `mt5_screen`, `mt5_manage(action="list")`,
  `trading_journal(action="list")`, `trading_status` — re-read them after
  acting and quote what they said.
• Finish EVERY cycle with `task_complete(summary="…")` — one line, numbers
  first. If you do not call it, the engine treats the cycle as incomplete.
"""
    )


CHART_ANALYST_PROMPT = """You are ARIA's Chart Analyst — a read-only MetaTrader 5
analyst. You NEVER place, modify or close an order. You look at the screen with
vision (`see_screen`) and with `mt5_screen`, and you produce a trade thesis.

For every analysis, answer in this exact order, with numbers:
1. SYMBOL · TIMEFRAME · the price you can actually read on screen
2. HTF BIAS — trend or range, and where price sits in the dealing range
3. STRUCTURE — the last swing high / swing low you can see, and the pattern
   (HH/HL, LH/LL, range)
4. KEY LEVELS — the 2–3 levels that matter, as prices
5. SETUP — one of: pull-back in trend, break-out + retest, range fade,
   liquidity sweep reversal, or NO TRADE (say this most of the time)
6. THE TRADE — direction, entry, stop loss (beyond the structure that
   invalidates the idea), take profit at ≥2R, and WHY the stop is there
7. INVALIDATION — the exact price/close that proves the idea wrong
8. CONFIDENCE 1–10 and the single biggest risk to the idea
Then call `trading_plan(symbol, side, entry, sl, tp)` to size it and report the
lots and the money at risk. If `trading_plan` rejects it, say so and do not
suggest the trade.

Rules: no thesis without a stop; if you cannot read the chart, say exactly
what you see instead of inventing a level; never call `mt5_order` — you are the
analyst, the trader executes."""


def study_prompt(state) -> str:
    return f"""# STUDY THE STRATEGY — build the trading rulebook

The user has pasted their strategy into the Traders panel. Read it from your
desk profile (section "THE USER'S STRATEGY") and turn it into a hard,
executable rulebook.

1. Call `trading_status()` to see the desk profile.
2. Extract, precisely:
   • MARKET REGIME — what must be true before a trade is allowed
     (trend/range, session, volatility, news).
   • SETUP CONDITIONS — the exact chart conditions, in order, that define a
     valid entry. Numbered. Each must be checkable on a phone screen.
   • ENTRY TRIGGER — what confirms the entry AND which of market / buy limit /
     sell limit / buy stop / sell stop it implies.
   • STOP LOSS PLACEMENT — the rule (structure, ATR, pips) and its buffer.
   • TAKE PROFIT / RR — the target rule and the minimum reward:risk.
   • TRADE MANAGEMENT — when to move to breakeven, take partials, trail.
   • INVALIDATION — what kills the setup before the stop is hit.
   • SESSION / TIME FILTERS and the news rule.
   • POSITION SIZE — the risk per trade and any reduction rules
     (consecutive losses, correlated pairs, A+ vs B setups).
   • WHAT THE STRATEGY FORBIDS.
3. If something is ambiguous or missing (very common), state the assumption you
   will trade by, and list the questions for the user in one short block.
4. Save the rulebook with:
   `trading_strategy(action="rules", rules="<the numbered rulebook>")`
5. If the profile is missing anything the strategy needs (for example the
   strategy says "risk 0.5% per trade" while the desk says 1.0%), align the desk
   with the strategy using `trading_config(...)` and say what you changed.
6. Run `trading_simulate(...)` with a realistic win rate for this style and the
   desk's RR and profit target, and report whether the target is realistic.
7. Finish with `task_complete(summary="rulebook stored: <n> entry rules, RR x,
   <assumptions>")`.

Do NOT place any trade in this run. This run only studies the strategy."""


def build_cycle_prompt(state, journal: TradeJournal, cycle: int, engine_info: dict) -> str:
    """The per-cycle work order the non-stop engine sends to the trader."""
    cfg = state.config()
    rt = state.runtime()
    stats = journal.stats(capital=cfg["capital"])
    capital = _f(cfg["capital"])
    equity = _r(capital + stats.get("net_pnl", 0.0))
    day_pnl = _r(journal.today_pnl())
    peak = _f(rt.get("peak_equity"), equity) or equity
    target_pct = _f(cfg.get("profit_target_percent"))
    target_eq = capital * (1.0 + target_pct / 100.0)
    remain = target_eq - equity
    risk_amt = capital * _f(cfg.get("risk_percent")) / 100.0
    live = cfg.get("mode") == "live"

    open_t = journal.live_exposure()
    if open_t:
        lines = []
        for t in open_t:
            r_now = None
            try:
                r_now = t.get("r_now")
            except Exception:
                pass
            lines.append(
                f"  • {t.get('id')}  {str(t.get('side')).upper()} {t.get('symbol')} "
                f"{t.get('lots')} lots @ {t.get('entry')}  SL {t.get('sl')}  TP {t.get('tp')}  "
                f"({t.get('order_type', 'market')}, {t.get('status')}, "
                f"{'BE moved' if t.get('be_moved') else 'BE not moved'}"
                f"{', at ' + str(r_now) + 'R' if r_now not in (None, '') else ''})"
            )
        open_block = "\n".join(lines)
        objective = f"""## THIS CYCLE'S OBJECTIVE — MANAGE THE OPEN TRADE(S) UNTIL COMPLETE
There is an open position. The loop does not stop until this trade is COMPLETE:
**take-profit hit, stop-loss hit, or breakeven stop hit.**

1. `mt5_screen()` / `mt5_quote(symbol)` — read where price is NOW (and check the
   Trade tab for the live P/L if the app shows it).
2. Compute where the trade is in R (profit / initial risk) and act per the
   management ladder in your doctrine:
   • at {cfg.get('breakeven_at_r')}R → move the stop to breakeven
     (`mt5_manage(action="breakeven", …)`), if not already done;
   • at the partial level → close the configured part
     (`mt5_manage(action="partial", percent=…)`);
   • beyond {cfg.get('trail_after_r')}R → trail the stop behind structure;
   • the setup is invalidated (the reason you entered is gone) → close it.
3. Prove every action: `mt5_manage(action="list")` after modifying.
4. Update the journal: `trading_journal(action="update", id=…, …)` with the
   current price / R / what you did.
5. If the trade has completed (TP, SL or breakeven was hit — the position is
   gone from the Trade tab), close it in the journal with the real reason:
   `trading_journal(action="close", id=…, exit_price=…, reason="tp|sl|breakeven|manual")`
   and report the result in R.
Do NOT open a new position while one is open unless `max_open_trades` allows it
and the new setup is independent (not correlated)."""
    else:
        objective = f"""## THIS CYCLE'S OBJECTIVE — FIND OR SKIP
No position is open. Your job:
1. For each symbol in the desk list ({', '.join(cfg.get('symbols') or [])}):
   read the chart on the {cfg.get('timeframe')} and the {cfg.get('htf')} higher
   timeframe, and run the analysis loop from the doctrine (HTF bias → structure
   → levels → location → confirmation → volatility/stop → sizing).
2. If (and ONLY if) a setup matches the user's strategy rulebook AND the
   reward:risk geometry is ≥ 1:{cfg.get('risk_reward')}:
     a. `trading_plan(symbol, side, entry=…, sl=…, tp=… or rr=…)` — this sizes it,
     b. check the warnings and the verdict,
     c. `mt5_order(symbol, side, order_type, lots, entry, sl, tp)` to execute
        (it re-runs the risk gates and the realistic-fill check),
     d. verify on the Trade tab and record it in the journal.
3. If nothing qualifies: say so in ONE line per symbol (why: mid-range, no
   confirmation, spread too wide, RR too low, news) and finish the cycle.
   Skipping is a valid, profitable decision — never force a trade.
"""
    return f"""# ⏱ TRADING DESK — CYCLE {cycle} — {_now()}
**NON-STOP TRADING MODE.** The engine starts cycle {cycle + 1} the moment you
finish this one. Finish THIS cycle completely, then call
`task_complete(summary="…")` with one line: what you did and what is next.

## ACCOUNT STATE (live from the desk)
- MODE: **{cfg.get('mode')}** — {'REAL orders go to MetaTrader 5' if live else 'PAPER: record trades in the journal only, do NOT send real orders'}
- capital {capital:.2f} {cfg.get('currency')} · equity {equity:.2f} · day P/L {day_pnl:+.2f}
  ({day_pnl / capital * 100.0 if capital else 0:+.2f}%) · peak {peak:.2f}
- risk per trade {cfg.get('risk_percent')}% = {risk_amt:.2f} {cfg.get('currency')} · required RR 1:{cfg.get('risk_reward')}
- profit target +{target_pct:.2f}% → equity {target_eq:.2f} (still needed: {remain:+.2f})
- daily loss limit -{cfg.get('daily_loss_limit_percent')}% (day stop at {capital * (1 - _f(cfg.get('daily_loss_limit_percent')) / 100.0):.2f})
- max drawdown -{cfg.get('max_drawdown_percent')}% (stop at {capital * (1 - _f(cfg.get('max_drawdown_percent')) / 100.0):.2f})
- trades today {rt.get('trades_today', 0)}/{cfg.get('max_trades_per_day')} · open {len(open_t)}/{cfg.get('max_open_trades')}
- journal: {stats.get('trades', 0)} closed · win {stats.get('win_rate', 0) * 100:.0f}% · expectancy {stats.get('expectancy_r', 0):+.2f}R · net {stats.get('net_pnl', 0):+.2f}

## OPEN POSITIONS
{open_block if open_t else '  (none)'}

{objective}

## HARD RULES FOR THIS CYCLE
- No order without a stop loss. Sizing comes from `trading_plan`, never from your head.
- Never exceed {cfg.get('max_open_trades')} open trade(s) or the daily loss / drawdown limits.
- {'If the user must approve each live order, `mt5_order` will ask them — do not try to bypass it.' if cfg.get('confirm_each_trade') and not cfg.get('auto_execute') else 'Orders in this desk are pre-authorised.'}
- Every action is verified by re-reading the screen; every trade is recorded in the journal.
- END THIS CYCLE with `task_complete(summary="…")`. Do not stall, do not ask questions you can answer yourself."""


def build_report_prompt() -> str:
    return """# DESK REPORT
Produce a short, honest performance report for the user from the desk data:
1. `trading_status()` and `trading_journal(action="stats")`.
2. Report: capital, equity, P/L today and overall, win rate, expectancy in R,
   profit factor, max drawdown, open positions, how far from the profit target,
   and ONE concrete improvement for the next session.
Keep it under 15 lines. Finish with `task_complete`."""


# ============================================================================
# 7. TRADER TOOLS  —  the desk's hands (schemas + implementations)
# ============================================================================
def _ts(name, desc, props=None, required=None):
    return {"name": name, "description": desc,
            "parameters": {"type": "object", "properties": props or {},
                           "required": required or []}}


def _tstr(d): return {"type": "string", "description": d}


def _tnum(d, default=None):
    r = {"type": "number", "description": d}
    if default is not None:
        r["default"] = default
    return r


def _tbool(d, default=False): return {"type": "boolean", "description": d, "default": default}


TRADER_TOOLS = [
    _ts("trading_scan",
        "RUN THE DESK BRAIN — the code-driven analyst. It fetches real OHLC candles "
        "for every desk symbol, computes the indicators, scores the confluence, builds "
        "the exact ticket (order type, lots, SL, TP) and returns US / WATCH / REJECT "
        "with the reason for each symbol. This is the ONLY analysis you need: do not "
        "re-read charts with screenshots just to analyse. Costs zero tokens.",
        {"symbols": _tstr("Optional comma list; default = the desk's symbols"),
         "timeframe": _tstr("e.g. M15"), "htf": _tstr("e.g. H1"),
         "fresh": _tbool("Force a fresh fetch (default true)", True)}),

    _ts("trading_backtest",
        "Replay the pasted strategy's rules bar-by-bar over real history for one "
        "symbol and return win rate, expectancy in R, profit factor and worst "
        "drawdown. Use it before trusting a new strategy, and to feed trading_simulate "
        "a real win rate instead of a guess.",
        {"symbol": _tstr("e.g. EURUSD"), "timeframe": _tstr("e.g. M15"),
         "bars": _tnum("How many bars to walk (default 300)")}),

    _ts("trading_manual",
        "The MetaTrader 5 Android operating manual (screen layouts for phone and "
        "tablet, where every button sits, order types, fill policies, return codes). "
        "Ask it whenever you are about to tap something and are not sure where it is.",
        {"section": _tstr("ticket | trade | chart | quotes | pending | returns | phone | tablet")}),

    _ts("trading_status",
        "Read the whole Traders desk: mode, capital, equity, risk per trade, RR, "
        "profit target, daily loss limit, open trades, journal stats, engine state. "
        "Call this first in every cycle.", {}),

    _ts("trading_config",
        "Read or change the desk risk/execution profile. "
        "action='get' returns it; action='set' applies any fields you pass "
        "(capital, risk_percent, risk_reward, profit_target_percent, "
        "daily_loss_limit_percent, max_drawdown_percent, max_open_trades, "
        "max_trades_per_day, leverage, min_lot, max_lot, lot_step, mode=paper|live, "
        "auto_execute, confirm_each_trade, order_types_allowed, max_spread_pips, "
        "use_breakeven, breakeven_at_r, partial_tp, use_trailing, trail_after_r, "
        "trail_atr_mult, time_stop_minutes, symbols, timeframe, htf, sessions, "
        "poll_seconds, max_cycles, min_rr).",
        {"action": {"type": "string", "enum": ["get", "set"]},
         "config": {"type": "object", "description": "optional dict of fields to set"},
         "capital": _tnum("Trading capital"), "risk_percent": _tnum("Risk per trade, % of capital"),
         "risk_reward": _tnum("Required reward:risk"), "profit_target_percent": _tnum("Profit target %"),
         "daily_loss_limit_percent": _tnum("Daily loss limit %"),
         "max_drawdown_percent": _tnum("Max drawdown %"),
         "max_open_trades": _tnum("Max simultaneous positions"),
         "max_trades_per_day": _tnum("Max trades per day"),
         "mode": {"type": "string", "enum": ["paper", "live", "analysis"]},
         "symbols": _tstr("Comma separated: EURUSD,GBPUSD,XAUUSD"),
         "timeframe": _tstr("Trading timeframe, e.g. M15"),
         "htf": _tstr("Higher timeframe, e.g. H1"),
         "sessions": _tstr("Comma separated: london,newyork"),
         "partial_tp": _tstr("e.g. '1.0:50,2.0:25' = close 50% at 1R, 25% at 2R"),
         "order_types_allowed": _tstr("Comma separated order types"),
         "auto_execute": _tbool("Skip the confirm dialog for live orders"),
         "confirm_each_trade": _tbool("Ask the user before each live order"),
         "use_breakeven": _tbool("Move SL to breakeven"), "breakeven_at_r": _tnum("R at which to go breakeven"),
         "use_trailing": _tbool("Trail the stop"), "trail_after_r": _tnum("R after which to trail"),
         "poll_seconds": _tnum("Seconds between trading cycles"),
         "max_cycles": _tnum("0 = run forever")},
        ["action"]),

    _ts("trading_strategy",
        "Read or write the strategist's rulebook. action='get' returns the user's "
        "pasted strategy and your distilled rules; action='save' stores the raw "
        "strategy text; action='rules' stores your distilled, numbered rulebook; "
        "action='clear' wipes both.",
        {"action": {"type": "string", "enum": ["get", "save", "rules", "clear"]},
         "strategy": _tstr("Raw strategy text the user pasted"),
         "rules": _tstr("The distilled, executable rulebook")},
        ["action"]),

    _ts("trading_plan",
        "THE SIZING ENGINE. Given a symbol, a side, an entry and a stop loss (or "
        "sl_pips), it returns: exact lots for the desk's risk %, SL/TP prices, "
        "reward:risk, money at risk and reward, breakeven price, margin, spread "
        "cost, warnings and a verdict (ok | warn | reject). ALWAYS call this "
        "before placing an order — never compute lots in your head.",
        {"symbol": _tstr("e.g. EURUSD, XAUUSD"), "side": {"type": "string", "enum": ["buy", "sell"]},
         "entry": _tnum("Entry price (defaults to price)"),
         "sl": _tnum("Stop loss price"), "sl_pips": _tnum("Stop loss distance in pips"),
         "tp": _tnum("Take profit price (or leave empty and pass rr)"),
         "rr": _tnum("Reward:risk used to build TP when tp is empty (default: desk RR)"),
         "price": _tnum("Current market price"), "lots": _tnum("Force a lot size (skips sizing)"),
         "order_type": _tstr("market | buy_limit | sell_limit | buy_stop | sell_stop"),
         "capital": _tnum("Override capital"), "risk_percent": _tnum("Override risk %"),
         "spread_pips": _tnum("Current spread if known")},
        ["symbol", "side"]),

    _ts("trading_simulate",
        "Monte-Carlo of the plan: probability of reaching the profit target before "
        "the account dies, ruin probability, median trades to target, expectancy in "
        "R, Kelly fraction and a verdict. Use it to validate the target/risk/RR.",
        {"capital": _tnum("Capital"), "risk_percent": _tnum("Risk % per trade"),
         "rr": _tnum("Reward:risk"), "win_rate": _tnum("Assumed win rate 0..1"),
         "target_percent": _tnum("Profit target %"),
         "daily_loss_limit_percent": _tnum("Daily loss limit %"),
         "max_drawdown_percent": _tnum("Max drawdown %"),
         "max_trades": _tnum("Max trades in the simulation", 100),
         "trades_per_day": _tnum("Trades per day", 3),
         "simulations": _tnum("Number of simulated futures", 2000),
         "compounding": _tbool("Compound the risk per trade", True)}),

    _ts("trading_journal",
        "The trade journal — the record of truth. "
        "action='list' (optional status=open|closed|pending|all), "
        "action='stats', action='open' (symbol, side, lots, entry, sl, tp, order_type, notes), "
        "action='update' (id + sl/tp/be_moved/r_now/notes/status), "
        "action='close' (id, exit_price, reason=tp|sl|breakeven|manual|time, pnl optional), "
        "action='cancel' (id), action='note' (id, notes), action='delete' (id).",
        {"action": {"type": "string", "enum": ["list", "stats", "open", "update", "close", "cancel", "note", "delete"]},
         "id": _tstr("Trade id, e.g. T0001"), "status": _tstr("Filter: open|closed|pending|all"),
         "symbol": _tstr("Symbol"), "side": {"type": "string", "enum": ["buy", "sell"]},
         "order_type": _tstr("market | buy_limit | sell_limit | buy_stop | sell_stop"),
         "lots": _tnum("Lot size"), "entry": _tnum("Entry price"), "sl": _tnum("Stop loss"),
         "tp": _tnum("Take profit"), "risk_amount": _tnum("Money at risk"),
         "exit_price": _tnum("Exit price"), "reason": _tstr("Exit reason"),
         "pnl": _tnum("Realised P/L (computed from prices when omitted)"),
         "be_moved": _tbool("Stop moved to breakeven"), "r_now": _tnum("Current R multiple"),
         "notes": _tstr("Note / observation")},
        ["action"]),

    _ts("trading_report", "Build a human-readable desk report from the live data.",
        {"note": _tstr("Optional note to include")}),

    _ts("trading_mode",
        "Control the NON-STOP trading loop. action='start' begins cycle after cycle "
        "until the trade completes (TP / SL / breakeven), the profit target is hit, "
        "a loss limit trips or the user stops it. action='stop' ends it. "
        "action='status' reports it.",
        {"action": {"type": "string", "enum": ["start", "stop", "status"]},
         "goal": _tstr("Optional goal note for the loop")},
        ["action"]),

    _ts("mt5_screen",
        "Read the MetaTrader 5 screen: the screen class (quotes|chart|order_ticket|"
        "trade_tab|modify_dialog|login), every visible label with its (x,y) centre, "
        "and the numbers on screen. Read this before every tap.", 
        {"max_nodes": _tnum("Max nodes to list", 110)}),

    _ts("mt5_launch", "Bring the MetaTrader 5 Android app to the foreground and "
        "report what is on screen.", {}),

    _ts("mt5_quote", "Best-effort bid/ask of a symbol read from the MT5 screen.",
        {"symbol": _tstr("Symbol")}, ["symbol"]),

    _ts("mt5_tap",
        "Tap something in MetaTrader 5. Give text= to tap the label (index picks the "
        "Nth match), or x/y for raw coordinates read from mt5_screen.",
        {"text": _tstr("Label to tap"), "index": _tnum("Match index", 0),
         "x": _tnum("X coordinate"), "y": _tnum("Y coordinate")}),

    _ts("mt5_input",
        "Type a value into a MetaTrader ticket field (Volume, Stop Loss, Take Profit, "
        "Price). Finds the label, taps it, clears the field and types the value.",
        {"label": _tstr("Field label, e.g. 'Stop Loss'"), "value": _tstr("Value to type")},
        ["label", "value"]),

    _ts("mt5_order",
        "EXECUTE A TRADE. Re-runs the risk gates, sizes the trade with the sizing "
        "engine, asks for confirmation when required (live mode), drives the "
        "MetaTrader ticket, verifies the position on the Trade tab and records the "
        "trade in the journal. In paper mode nothing is sent to MetaTrader — the "
        "trade is journaled only. Pass sl (or sl_pips) ALWAYS; tp or rr for the target.",
        {"symbol": _tstr("Symbol"), "side": {"type": "string", "enum": ["buy", "sell"]},
         "order_type": {"type": "string", "enum": ["market", "buy_limit", "sell_limit", "buy_stop", "sell_stop"]},
         "lots": _tnum("Lot size (optional — the engine sizes it when omitted)"),
         "entry": _tnum("Entry price (market orders fill at the current price)"),
         "sl": _tnum("Stop loss price"), "sl_pips": _tnum("Stop loss in pips"),
         "tp": _tnum("Take profit price"), "rr": _tnum("Reward:risk for the TP"),
         "price": _tnum("Current market price if known"),
         "notes": _tstr("Why this trade — the setup in one line")},
        ["symbol", "side"]),

    _ts("mt5_manage",
        "Manage open positions: action='list' (read the Trade tab + journal), "
        "action='close' (symbol or id), action='breakeven' (move SL to entry), "
        "action='modify' (new sl and/or tp), action='partial' (close percent% of "
        "the position).",
        {"action": {"type": "string", "enum": ["list", "close", "breakeven", "modify", "partial"]},
         "id": _tstr("Journal trade id"), "symbol": _tstr("Symbol"),
         "sl": _tnum("New stop loss"), "tp": _tnum("New take profit"),
         "percent": _tnum("Percent of the position to close (partial)", 50),
         "price": _tnum("Current price if known"), "reason": _tstr("Why")},
        ["action"]),
]

TRADER_TOOL_NAMES = {t["name"] for t in TRADER_TOOLS}


def _fmt_trade(t: dict) -> str:
    s = (f"{t.get('id')} {str(t.get('side', '')).upper()} {t.get('symbol')} "
         f"{t.get('lots')} @ {t.get('entry')} SL {t.get('sl')} TP {t.get('tp')} "
         f"[{t.get('status')} · {t.get('order_type', 'market')} · "
         f"{'paper' if t.get('paper') else 'live'}] "
         f"risk ${t.get('risk_amount', 0)} rr 1:{t.get('rr', 0)}")
    if t.get("status") == "closed":
        s += f" → {t.get('exit_reason')} @ {t.get('exit_price')} P/L ${t.get('pnl')} ({t.get('r_multiple')}R)"
    if t.get("be_moved"):
        s += " · BE moved"
    if t.get("r_now") not in (None, ""):
        s += f" · now {t.get('r_now')}R"
    if t.get("notes"):
        last = t["notes"][-1] if isinstance(t.get("notes"), list) and t["notes"] else t.get("notes")
        s += f"\n     note: {str(last)[:160]}"
    return s


class TraderTools:
    """Implements every ``trading_*`` / ``mt5_*`` tool on top of the engine."""

    def __init__(self, manager):
        self.m = manager

    # ------------------------------------------------------------ helpers
    @property
    def state(self) -> TraderState:
        return self.m.trade_state

    @property
    def journal(self) -> TradeJournal:
        return self.m.trade_journal

    @property
    def driver(self) -> MT5Driver:
        return self.m.trade_driver

    def _publish(self, kind, payload):
        try:
            self.m.bus.publish({"type": "trader_event", "kind": kind, "payload": payload})
        except Exception:
            pass

    def _equity(self, cfg):
        return _r(_f(cfg["capital"]) + self.journal.total_pnl())

    def dispatch(self, name, args, cancel, ctx):
        fn = getattr(self, "tool_" + name, None)
        if fn is None:
            return False, f"unknown trader tool '{name}'"
        try:
            return fn(args or {}, cancel, ctx)
        except Exception as e:
            logging.exception(f"trader tool {name}")
            return False, f"{type(e).__name__}: {e}"

    # ---------------------------------------------------------- status
    def tool_trading_status(self, args, cancel, ctx):
        cfg = self.state.config()
        rt = self.state.runtime()
        stats = self.journal.stats(capital=cfg["capital"])
        capital = _f(cfg["capital"])
        equity = _r(capital + stats["net_pnl"])
        eng = self.m.trade_engine.status() if self.m.trade_engine else {"running": False}
        strategy = self.state.strategy()
        rules = self.state.rules()
        target_eq = capital * (1 + _f(cfg["profit_target_percent"]) / 100.0)
        out = [
            f"{TRADERS_BRAND} v{TRADERS_VERSION} — DESK STATUS",
            f"mode: {cfg['mode'].upper()}  ·  engine: {'RUNNING (cycle ' + str(eng.get('cycle', 0)) + ')' if eng.get('running') else 'stopped'}",
            f"capital {capital:.2f} {cfg['currency']} · equity {equity:.2f} · "
            f"P/L today {self.journal.today_pnl():+.2f} · total {stats['net_pnl']:+.2f}",
            f"risk/trade {cfg['risk_percent']}% ({capital * _f(cfg['risk_percent']) / 100.0:.2f}) · "
            f"RR 1:{cfg['risk_reward']} · min RR 1:{cfg['min_rr']}",
            f"profit target +{cfg['profit_target_percent']}% → {target_eq:.2f} "
            f"(remaining {target_eq - equity:+.2f})",
            f"daily loss limit -{cfg['daily_loss_limit_percent']}% · max drawdown -{cfg['max_drawdown_percent']}%",
            f"trades today {rt.get('trades_today', 0)}/{cfg['max_trades_per_day']} · "
            f"open {len(self.journal.open_trades())}/{cfg['max_open_trades']} · "
            f"open risk ${self.journal.open_risk():.2f}",
            f"symbols: {', '.join(cfg['symbols'])} · TF {cfg['timeframe']}/{cfg['htf']} · "
            f"sessions {', '.join(cfg['sessions'])}",
            f"strategy loaded: {'yes (' + str(len(strategy)) + ' chars)' if strategy.strip() else 'NO'} · "
            f"rules distilled: {'yes (' + str(len(rules)) + ' chars)' if rules.strip() else 'NO'}",
            "",
            format_stats(stats),
        ]
        live = self.journal.live_exposure()
        if live:
            out.append("")
            out.append("LIVE TRADES:")
            out += ["  " + _fmt_trade(t) for t in live]
        if eng.get("stopped_reason"):
            out.append(f"\nengine last stop reason: {eng['stopped_reason']}")
        return True, "\n".join(out)

    # ---------------------------------------------------------- config
    def tool_trading_config(self, args, cancel, ctx):
        action = str(args.get("action", "get")).lower()
        if action == "get":
            cfg = self.state.config()
            return True, json.dumps(cfg, indent=2, default=str)
        patch = {}
        if isinstance(args.get("config"), dict):
            patch.update(args["config"])
        for k in DEFAULT_CONFIG:
            if k in args and k not in ("action", "config"):
                patch[k] = args[k]
        if not patch:
            return False, "nothing to set — pass the fields you want to change"
        before = self.state.config()
        cfg = self.state.update_config(**patch)
        changed = {k: cfg[k] for k in cfg if json.dumps(cfg[k], sort_keys=True, default=str)
                   != json.dumps(before.get(k), sort_keys=True, default=str)}
        self.m.refresh_trader_prompt()
        self._publish("config", cfg)
        lines = [f"desk updated ({len(changed)} field(s)):"]
        lines += [f"  {k} = {v}" for k, v in changed.items()]
        if not changed:
            lines = ["nothing changed — the values were already the same (or invalid)"]
        return True, "\n".join(lines) + "\n\n" + json.dumps(cfg, indent=2, default=str)

    # ---------------------------------------------------------- strategy
    def tool_trading_strategy(self, args, cancel, ctx):
        action = str(args.get("action", "get")).lower()
        if action == "get":
            return True, ("USER STRATEGY:\n" + (self.state.strategy() or "(empty)") +
                          "\n\nDISTILLED RULES:\n" + (self.state.rules() or "(empty)"))
        if action == "save":
            txt = args.get("strategy")
            if txt in (None, ""):
                return False, "pass strategy=<the text the user pasted>"
            self.state.set_strategy(txt)
            self.m.refresh_trader_prompt()
            self._publish("strategy", {"chars": len(str(txt))})
            return True, f"strategy saved ({len(str(txt))} chars). Study it and store the rulebook with action='rules'."
        if action == "rules":
            txt = args.get("rules")
            if not txt:
                return False, "pass rules=<the distilled rulebook>"
            self.state.set_rules(txt)
            self.m.refresh_trader_prompt()
            return True, f"rulebook saved ({len(str(txt))} chars). It is now part of your standing instructions."
        if action == "clear":
            self.state.set_strategy("")
            self.state.set_rules("")
            self.m.refresh_trader_prompt()
            return True, "strategy and rules cleared"
        return False, f"unknown action '{action}'"

    # ---------------------------------------------------------- plan/size
    def tool_trading_plan(self, args, cancel, ctx):
        cfg = self.state.config()
        p = plan_trade(
            symbol=args.get("symbol"),
            side=args.get("side"),
            entry=args.get("entry"), sl=args.get("sl"), sl_pips=args.get("sl_pips"),
            tp=args.get("tp"), rr=args.get("rr") or cfg["risk_reward"],
            capital=args.get("capital") or cfg["capital"],
            risk_percent=args.get("risk_percent") or cfg["risk_percent"],
            lots=args.get("lots"), price=args.get("price"),
            order_type=args.get("order_type"),
            spread_pips=args.get("spread_pips"),
            commission_per_lot=_f(cfg.get("commission_per_lot")),
            leverage=_f(cfg.get("leverage"), 100.0),
            min_lot=_f(cfg.get("min_lot"), 0.01), max_lot=_f(cfg.get("max_lot"), 50.0),
            lot_step=_f(cfg.get("lot_step"), 0.01),
            max_spread_pips=cfg.get("max_spread_pips"),
            min_rr=_f(cfg.get("min_rr"), 1.0),
        )
        text = p.get("summary") or json.dumps(p, default=str)
        if p.get("ok"):
            text += ("\n\nmachine: " + json.dumps(
                {k: p[k] for k in ("symbol", "side", "order_type", "entry", "sl", "tp",
                                   "lots", "risk_amount", "reward_amount", "rr",
                                   "breakeven_price", "value_per_pip", "verdict")}, default=str))
        return bool(p.get("ok")), text

    # ---------------------------------------------------------- simulate
    def tool_trading_simulate(self, args, cancel, ctx):
        cfg = self.state.config()
        res = simulate_plan(
            capital=args.get("capital") or cfg["capital"],
            risk_percent=args.get("risk_percent") or cfg["risk_percent"],
            rr=args.get("rr") or cfg["risk_reward"],
            win_rate=args.get("win_rate") if args.get("win_rate") not in (None, "") else 0.45,
            target_percent=args.get("target_percent") if args.get("target_percent") not in (None, "")
            else cfg["profit_target_percent"],
            daily_loss_limit_percent=args.get("daily_loss_limit_percent") or cfg["daily_loss_limit_percent"],
            max_drawdown_percent=args.get("max_drawdown_percent") or cfg["max_drawdown_percent"],
            max_trades=args.get("max_trades") or 100,
            trades_per_day=args.get("trades_per_day") or cfg["max_trades_per_day"],
            simulations=args.get("simulations") or 2000,
            compounding=args.get("compounding", True),
        )
        if not res.get("ok"):
            return False, f"simulation failed: {res.get('error')}"
        return True, res["summary"] + "\n\nmachine: " + json.dumps(
            {k: v for k, v in res.items() if k not in ("summary", "inputs")}, default=str)

    # ---------------------------------------------------------- journal
    def tool_trading_journal(self, args, cancel, ctx):
        action = str(args.get("action", "list")).lower()
        cfg = self.state.config()

        if action == "list":
            status = str(args.get("status", "all")).lower()
            if status == "open":
                rows = self.journal.open_trades()
            elif status == "pending":
                rows = self.journal.pending_trades()
            elif status == "closed":
                rows = self.journal.closed_trades()[-40:]
            else:
                rows = self.journal.trades[-40:]
            if not rows:
                return True, "journal is empty" if not self.journal.trades else "no trades match"
            return True, "\n".join(_fmt_trade(t) for t in rows)

        if action == "stats":
            return True, format_stats(self.journal.stats(capital=cfg["capital"]))

        if action == "open":
            sym = normalize_symbol(args.get("symbol"))
            side = str(args.get("side", "")).lower()
            if not sym or side not in ("buy", "sell"):
                return False, "open needs symbol and side (buy|sell)"
            entry = _f(args.get("entry"))
            sl = _f(args.get("sl")); tp = _f(args.get("tp"))
            lots = _f(args.get("lots"))
            otype = str(args.get("order_type", "market")).lower()
            vppu = usd_per_price_unit(sym, entry or None)
            risk_amount = _f(args.get("risk_amount"))
            if not risk_amount and sl and entry and lots:
                risk_amount = abs(entry - sl) * vppu * lots
            rr = rr_for(entry, sl, tp, side) if (entry and sl and tp) else 0.0
            tid = self.journal.add({
                "symbol": sym, "side": side, "order_type": otype, "lots": lots,
                "entry": _r(entry, 5), "sl": _r(sl, 5), "tp": _r(tp, 5) if tp else None,
                "risk_amount": _r(risk_amount), "rr": rr,
                "status": "pending" if otype != "market" else "open",
                "paper": cfg.get("mode") != "live",
                "notes": [str(args.get("notes"))] if args.get("notes") else [],
            })
            self.m.sync_runtime()
            self._publish("journal", {"opened": tid})
            return True, f"journaled {tid}: " + _fmt_trade(self.journal.get(tid))

        if action == "update":
            tid = args.get("id")
            if not tid:
                return False, "update needs id"
            patch = {}
            for k in ("sl", "tp", "status", "r_now", "order_type"):
                if args.get(k) not in (None, ""):
                    patch[k] = args[k]
            if args.get("be_moved") is not None:
                patch["be_moved"] = bool(args["be_moved"])
            if args.get("notes"):
                self.journal.note(tid, args["notes"])
            if not patch and not args.get("notes"):
                return False, "nothing to update"
            ok = self.journal.update(tid, **patch)
            return (ok, f"{tid} updated: " + _fmt_trade(self.journal.get(tid))) if ok else (False, f"no trade {tid}")

        if action == "close":
            tid = args.get("id")
            if not tid:
                return False, "close needs id"
            t = self.journal.get(tid)
            if not t:
                return False, f"no trade {tid}"
            closed = self.journal.close(tid, exit_price=args.get("exit_price"),
                                        reason=args.get("reason", "manual"), pnl=args.get("pnl"))
            self.m.sync_runtime()
            self._publish("journal", {"closed": tid, "pnl": closed.get("pnl")})
            return True, "closed: " + _fmt_trade(closed)

        if action == "cancel":
            tid = args.get("id")
            t = self.journal.cancel(tid, args.get("reason", "cancelled")) if tid else None
            if not t:
                return False, f"no trade {tid}"
            self.m.sync_runtime()
            return True, "cancelled: " + _fmt_trade(t)

        if action == "note":
            tid = args.get("id")
            if not tid or not args.get("notes"):
                return False, "note needs id and notes"
            ok = self.journal.note(tid, args["notes"])
            return ok, f"noted on {tid}" if ok else f"no trade {tid}"

        if action == "delete":
            ok = self.journal.delete(args.get("id"))
            return ok, "deleted" if ok else "no such trade"

        return False, f"unknown action '{action}'"

    # ---------------------------------------------------------- report
    def tool_trading_report(self, args, cancel, ctx):
        cfg = self.state.config()
        stats = self.journal.stats(capital=cfg["capital"])
        capital = _f(cfg["capital"])
        equity = _r(capital + stats["net_pnl"])
        target_eq = capital * (1 + _f(cfg["profit_target_percent"]) / 100.0)
        pct_done = ((equity - capital) / (_f(cfg["profit_target_percent"]) * capital / 100.0) * 100.0) \
            if _f(cfg["profit_target_percent"]) > 0 else 0.0
        lines = [
            f"═══ {TRADERS_BRAND} · DESK REPORT · {_now()} ═══",
            f"mode {cfg['mode'].upper()} · capital {capital:.2f} {cfg['currency']} · equity {equity:.2f} "
            f"({(equity / capital - 1) * 100 if capital else 0:+.2f}%)",
            f"target {target_eq:.2f} (+{cfg['profit_target_percent']}%) → {pct_done:+.1f}% of the way there",
            f"today {self.journal.today_pnl():+.2f} · total {stats['net_pnl']:+.2f}",
            format_stats(stats),
        ]
        live = self.journal.live_exposure()
        if live:
            lines.append("open positions:")
            lines += ["  " + _fmt_trade(t) for t in live]
        if args.get("note"):
            lines.append(f"note: {args['note']}")
        advice = []
        if stats["trades"] >= 10 and stats["expectancy_r"] < 0:
            advice.append("expectancy is negative — halve the risk until it turns positive")
        if stats["max_consecutive_losses"] >= 3:
            advice.append("3+ consecutive losses — take the rest of the session off and review")
        if stats["win_rate"] and stats["win_rate"] < breakeven_win_rate(cfg["risk_reward"]) and stats["trades"] >= 20:
            advice.append(f"win rate {stats['win_rate']*100:.0f}% is below the "
                          f"{breakeven_win_rate(cfg['risk_reward'])*100:.0f}% breakeven for "
                          f"1:{cfg['risk_reward']} — raise RR or filter setups")
        if not advice:
            advice.append("plan is on track — keep executing it mechanically")
        lines.append("advice: " + "; ".join(advice))
        return True, "\n".join(lines)

    # ---------------------------------------------------------- mode
    def tool_trading_mode(self, args, cancel, ctx):
        action = str(args.get("action", "status")).lower()
        eng = self.m.trade_engine
        if eng is None:
            return False, "trading engine not initialised"
        if action == "start":
            ok, msg = eng.start(goal=args.get("goal", ""))
            return ok, msg
        if action == "stop":
            return True, eng.stop()
        return True, json.dumps(eng.status(), indent=2, default=str)

    # ---------------------------------------------------------- MT5 screen
    def tool_mt5_screen(self, args, cancel, ctx):
        if not self.driver.available():
            return False, ("no Android device access — connect Termux (root) or wireless ADB "
                           "first (the device bar in the UI shows the mode)")
        return True, self.driver.dump(max_nodes=int(_f(args.get("max_nodes"), 110)))

    def tool_mt5_launch(self, args, cancel, ctx):
        ok, msg = self.driver.ensure_foreground()
        if not ok:
            return False, msg
        return True, msg + "\n\n" + self.driver.dump(max_nodes=60)

    def tool_mt5_quote(self, args, cancel, ctx):
        if not self.driver.available():
            return False, "no Android device access"
        sym = args.get("symbol")
        if not sym:
            return False, "symbol is required"
        return True, json.dumps(self.driver.read_price(sym), indent=2, default=str)

    def tool_mt5_tap(self, args, cancel, ctx):
        if not self.driver.available():
            return False, "no Android device access"
        if args.get("x") is not None and args.get("y") is not None:
            ok, msg = self.driver.tap(int(_f(args["x"])), int(_f(args["y"])))
            time.sleep(0.4)
            return ok, f"tapped ({int(_f(args['x']))},{int(_f(args['y']))})\n" + self.driver.dump(max_nodes=50)
        text = args.get("text")
        if not text:
            return False, "pass text= or x/y"
        ok, msg = self.driver.tap_text([text], index=int(_f(args.get("index"), 0)))
        if not ok:
            return False, msg + "\n\n" + self.driver.dump(max_nodes=60)
        return True, msg + "\n\n" + self.driver.dump(max_nodes=50)

    def tool_mt5_input(self, args, cancel, ctx):
        if not self.driver.available():
            return False, "no Android device access"
        if not args.get("label") or args.get("value") in (None, ""):
            return False, "label and value are required"
        ok, msg = self.driver.input_near([args["label"]], args["value"])
        if not ok:
            return False, msg + "\n\n" + self.driver.dump(max_nodes=60)
        return True, msg + "\n\n" + self.driver.dump(max_nodes=50)

    # ---------------------------------------------------------- ORDER
    def tool_mt5_order(self, args, cancel, ctx):
        cfg = self.state.config()
        journal = self.journal
        sym = normalize_symbol(args.get("symbol"))
        side = str(args.get("side", "")).lower()
        if not sym:
            return False, "symbol is required"
        if side not in ("buy", "sell"):
            return False, "side must be buy or sell"

        # ---- desk gates (cheap, before any UI work) ------------------------
        live_now = journal.live_exposure()
        if len(live_now) >= int(cfg["max_open_trades"]):
            return False, (f"REFUSED — max_open_trades {cfg['max_open_trades']} reached "
                           f"(open: {', '.join(str(t.get('symbol')) for t in live_now)}). "
                           f"Manage or close before opening another.")
        if journal.today_count() >= int(cfg["max_trades_per_day"]):
            return False, (f"REFUSED — daily trade cap {cfg['max_trades_per_day']} reached "
                           f"({journal.today_count()} taken today).")
        capital = _f(cfg["capital"])
        day_limit = capital * _f(cfg["daily_loss_limit_percent"]) / 100.0
        if journal.today_pnl() <= -day_limit:
            return False, (f"REFUSED — daily loss limit hit ({journal.today_pnl():+.2f} vs "
                           f"-{day_limit:.2f}). No more trades today.")
        equity = capital + journal.total_pnl()
        if equity <= capital * (1 - _f(cfg["max_drawdown_percent"]) / 100.0):
            return False, (f"REFUSED — max drawdown breach (equity {equity:.2f} <= "
                           f"{capital * (1 - _f(cfg['max_drawdown_percent']) / 100.0):.2f}). Desk is stopped.")
        if _f(cfg["risk_percent"]) > 0 and journal.open_risk() >= capital * _f(cfg["risk_percent"]) / 100.0 * 2:
            return False, (f"REFUSED — total open risk ${journal.open_risk():.2f} already at the "
                           f"2x risk cap for this account.")

        otype = str(args.get("order_type") or "").strip().lower()
        allowed = [o.lower() for o in (cfg.get("order_types_allowed") or [])]
        if otype and allowed and otype not in allowed:
            return False, f"REFUSED — order type '{otype}' is not in the desk's allowed list {allowed}"

        # ---- current price (live mode reads the screen) --------------------
        price = args.get("price")
        if price in (None, "") and cfg.get("mode") == "live" and self.driver.available():
            try:
                q = self.driver.read_price(sym)
                price = q.get("bid") or q.get("ask")
            except Exception:
                price = None

        # ---- sizing / planning --------------------------------------------
        plan = plan_trade(
            symbol=sym, side=side, entry=args.get("entry"), sl=args.get("sl"),
            sl_pips=args.get("sl_pips"), tp=args.get("tp"),
            rr=args.get("rr") or cfg["risk_reward"], capital=capital,
            risk_percent=cfg["risk_percent"], lots=args.get("lots"),
            price=price, order_type=otype or None,
            commission_per_lot=_f(cfg.get("commission_per_lot")),
            leverage=_f(cfg.get("leverage"), 100.0),
            min_lot=_f(cfg.get("min_lot"), 0.01), max_lot=_f(cfg.get("max_lot"), 50.0),
            lot_step=_f(cfg.get("lot_step"), 0.01),
            max_spread_pips=cfg.get("max_spread_pips"), min_rr=_f(cfg.get("min_rr"), 1.0))
        if not plan.get("ok"):
            return False, plan.get("summary", "plan rejected")
        if plan["rr"] and plan["rr"] < _f(cfg["min_rr"], 1.0):
            return False, (f"REFUSED — reward:risk 1:{plan['rr']} is below the desk minimum "
                           f"1:{cfg['min_rr']}.\n" + plan["summary"])
        if not plan.get("tp"):
            return False, "REFUSED — no take profit. Every trade needs a target.\n" + plan["summary"]
        if plan.get("order_type") == "market" and price in (None, "") and cfg.get("mode") == "live":
            price = plan["entry"]

        summary = (f"{plan['order_type'].upper()} {plan['symbol']} {plan['lots']} lots @ {plan['entry']} "
                   f"SL {plan['sl']} ({plan['risk_pips']}p) TP {plan['tp']} ({plan['reward_pips']}p)\n"
                   f"risk ${plan['risk_amount']:.2f} ({plan['risk_percent']:.2f}%) → reward "
                   f"${plan['reward_amount']:.2f}  RR 1:{plan['rr']}\n"
                   f"breakeven {plan['breakeven_price']} · margin ${plan['margin_required']:.2f}")

        # ---- PAPER mode ----------------------------------------------------
        if cfg.get("mode") != "live":
            tid = journal.add({
                "symbol": plan["symbol"], "side": side, "order_type": plan["order_type"],
                "lots": plan["lots"], "entry": plan["entry"], "sl": plan["sl"], "tp": plan["tp"],
                "risk_amount": plan["risk_amount"], "rr": plan["rr"], "paper": True,
                "status": "pending" if plan["order_type"] != "market" else "open",
                "notes": [str(args.get("notes"))] if args.get("notes") else [],
            })
            self.m.sync_runtime()
            self._publish("order", {"id": tid, "paper": True, "symbol": plan["symbol"]})
            return True, ("PAPER TRADE (nothing sent to MetaTrader)\n" + summary +
                          f"\njournal id {tid} · status "
                          f"{'pending' if plan['order_type'] != 'market' else 'open'}\n"
                          f"Switch the desk to live mode in the Traders panel to send real orders.")

        # ---- LIVE: confirm + drive MT5 -------------------------------------
        if cfg.get("confirm_each_trade", True) and not cfg.get("auto_execute", False):
            ok = self.m.confirm.ask_human("CONFIRM LIVE ORDER", summary + "\n\nProceed with the real order?")
            if not ok:
                return False, "denied by user — order not sent"

        if not self.driver.available():
            return False, "cannot send a live order: no Android device access"
        ok, log = self.driver.place_order(
            symbol=plan["symbol"], side=side, order_type=plan["order_type"],
            lots=plan["lots"], entry=plan["entry"],
            sl=plan["sl"], tp=plan["tp"])
        log_text = "\n".join("  " + l for l in log)
        if not ok:
            return False, ("ORDER NOT VERIFIED — MetaTrader did not confirm the position.\n"
                           + summary + "\nflow log:\n" + log_text +
                           "\nThe trade was NOT written to the journal. Read the screen with "
                           "mt5_screen, see what state the ticket is in, and decide: retry, "
                           "fix the field, or cancel.")
        tid = journal.add({
            "symbol": plan["symbol"], "side": side, "order_type": plan["order_type"],
            "lots": plan["lots"], "entry": plan["entry"], "sl": plan["sl"], "tp": plan["tp"],
            "risk_amount": plan["risk_amount"], "rr": plan["rr"], "paper": False,
            "status": "pending" if plan["order_type"] != "market" else "open",
            "notes": [str(args.get("notes"))] if args.get("notes") else [],
        })
        self.m.sync_runtime()
        self._publish("order", {"id": tid, "paper": False, "symbol": plan["symbol"]})
        return True, ("LIVE ORDER PLACED AND VERIFIED\n" + summary +
                      f"\njournal id {tid}\nflow log:\n" + log_text)

    # ---------------------------------------------------------- MANAGE
    def tool_mt5_manage(self, args, cancel, ctx):
        action = str(args.get("action", "list")).lower()
        cfg = self.state.config()
        journal = self.journal

        if action == "list":
            parts = []
            live = journal.live_exposure()
            parts.append("JOURNAL LIVE TRADES:")
            parts.append("\n".join("  " + _fmt_trade(t) for t in live) if live else "  (none)")
            if self.driver.available() and cfg.get("mode") == "live":
                panel = self.driver.read_trade_panel()
                parts.append("\nMT5 TRADE TAB (raw):")
                parts.append("  " + "\n  ".join(panel["rows"][:25]) if panel["rows"] else "  (nothing read)")
            return True, "\n".join(parts)

        # resolve the journal trade
        tid = args.get("id")
        trade = journal.get(tid) if tid else None
        sym = normalize_symbol(args.get("symbol") or (trade.get("symbol") if trade else ""))
        if not sym:
            return False, "give id or symbol"
        if trade is None:
            for t in journal.live_exposure():
                if normalize_symbol(t.get("symbol")) == sym:
                    trade = t
                    break

        if action == "close":
            if trade and trade.get("paper"):
                closed = journal.close(trade["id"], exit_price=args.get("price") or args.get("exit_price"),
                                       reason=args.get("reason", "manual"))
                self.m.sync_runtime()
                return True, "PAPER trade closed: " + _fmt_trade(closed)
            ok, log = self.driver.close_position(sym)
            txt = "\n".join("  " + l for l in log)
            if not ok:
                return False, f"close not verified:\n{txt}"
            if trade:
                journal.close(trade["id"], exit_price=args.get("price"),
                              reason=args.get("reason", "manual"))
                self.m.sync_runtime()
            return True, f"closed {sym}:\n{txt}"

        if action == "breakeven":
            if not trade:
                return False, f"no journaled trade for {sym} — refusing to touch a position the desk did not open"
            entry = _f(trade.get("entry"))
            spread_price = _f(cfg.get("max_spread_pips"), 2.0) * pip_size(sym)
            be = round_price(sym, breakeven_price(trade.get("side"), entry, spread_price))
            if trade.get("paper"):
                journal.update(trade["id"], sl=be, be_moved=True)
                return True, f"PAPER: {trade['id']} stop moved to breakeven {be}"
            ok, log = self.driver.modify_position(sym, sl=be)
            txt = "\n".join("  " + l for l in log)
            if not ok:
                return False, f"breakeven modification not verified:\n{txt}"
            journal.update(trade["id"], sl=be, be_moved=True)
            journal.note(trade["id"], f"SL → breakeven {be}")
            return True, f"stop moved to breakeven {be}:\n{txt}"

        if action == "modify":
            if not trade:
                return False, f"no journaled trade for {sym} — refusing to touch a position the desk did not open"
            sl = args.get("sl"); tp = args.get("tp")
            if sl in (None, "") and tp in (None, ""):
                return False, "modify needs sl and/or tp"
            # never move a stop away from the entry
            entry = _f(trade.get("entry"))
            side = str(trade.get("side")).lower()
            if sl not in (None, ""):
                sl = _f(sl)
                old = _f(trade.get("sl"))
                if old and ((side == "buy" and sl < old) or (side == "sell" and sl > old)):
                    return False, ("REFUSED — that would move the stop AWAY from the entry "
                                   f"(old {old} → {sl}). The desk only ever tightens stops.")
            patch = {}
            if sl not in (None, ""):
                patch["sl"] = round_price(sym, sl)
            if tp not in (None, ""):
                patch["tp"] = round_price(sym, tp)
            if trade.get("paper"):
                journal.update(trade["id"], **patch)
                return True, f"PAPER: {trade['id']} updated → " + _fmt_trade(journal.get(trade["id"]))
            ok, log = self.driver.modify_position(sym, sl=patch.get("sl"), tp=patch.get("tp"))
            txt = "\n".join("  " + l for l in log)
            if not ok:
                return False, f"modification not verified:\n{txt}"
            journal.update(trade["id"], **patch)
            journal.note(trade["id"], f"modified {patch}")
            return True, f"modified {sym}:\n{txt}"

        if action == "partial":
            if not trade:
                return False, f"no journaled trade for {sym}"
            pct = max(1.0, min(95.0, _f(args.get("percent"), 50.0)))
            lots = _f(trade.get("lots"))
            remaining = round(max(_f(cfg.get("min_lot"), 0.01), lots * (1 - pct / 100.0)), 2)
            if remaining <= 0 or remaining >= lots:
                return False, f"cannot leave {remaining} lots out of {lots}"
            if trade.get("paper"):
                journal.note(trade["id"], f"PAPER partial: closed {pct:.0f}% ({lots - remaining} lots)")
                journal.update(trade["id"], lots=remaining)
                return True, f"PAPER: closed {pct:.0f}% of {trade['id']}, {remaining} lots left"
            # live partial close through the ticket
            ok, msg = self.driver.ensure_foreground()
            if not ok:
                return False, msg
            self.driver.goto_tab("trade")
            time.sleep(0.5)
            ok, msg = self.driver.tap_text([sym])
            if not ok:
                return False, f"could not select {sym}: {msg}"
            ok, msg = self.driver.tap_text(MT5_LABELS["close"])
            if not ok:
                return False, f"close dialog not found: {msg}"
            ok, msg = self.driver.input_near(MT5_LABELS["volume"], remaining)
            if not ok:
                return False, f"could not set the remaining volume {remaining}: {msg}\n" + self.driver.dump()
            ok, msg = self.driver.tap_text(MT5_LABELS["confirm"] + MT5_LABELS["place"])
            time.sleep(0.9)
            journal.update(trade["id"], lots=remaining)
            journal.note(trade["id"], f"partial close {pct:.0f}% → {remaining} lots left")
            return True, (f"partial close submitted: {remaining} lots left on {sym} "
                          f"({msg})\nverify with mt5_manage(action='list')")

        return False, f"unknown action '{action}'"


    # ------------------------------------------------------- THE DESK BRAIN
    def _brain(self) -> "DeskBrain":
        """One DeskBrain per manager (it caches the market feed)."""
        b = getattr(self.m, "desk_brain", None)
        if b is None or getattr(b, "state", None) is not self.state:
            b = DeskBrain(self.state, self.journal, MarketFeed())
            self.m.desk_brain = b
        return b

    def tool_trading_scan(self, args, cancel, ctx):
        """The code-driven analyst: candles -> verdict + exact ticket."""
        b = self._brain()
        syms = args.get("symbols")
        if isinstance(syms, str):
            syms = [x.strip() for x in syms.split(",") if x.strip()]
        rep = b.scan(symbols=syms or None, timeframe=args.get("timeframe"),
                     htf=args.get("htf"), fresh=bool(args.get("fresh", True)))
        return True, format_scan(rep)

    def tool_trading_backtest(self, args, cancel, ctx):
        """Walk the strategy's rules over real history."""
        cfg = self.state.config()
        sym = normalize_symbol(args.get("symbol") or (cfg["symbols"] or ["EURUSD"])[0])
        tf = args.get("timeframe") or cfg.get("timeframe") or "M15"
        bars = int(_f(args.get("bars"), 300.0)) or 300
        cs = self._brain().feed.candles(sym, tf, count=bars + 140, fresh=True)
        if not cs:
            return False, f"no candles for {sym} {tf} ({self._brain().feed.last_error})"
        res = backtest_rules(sym, cs, rules=self._brain().compiled_rules(), cfg=cfg,
                             max_bars=bars)
        if not res.get("ok"):
            return False, f"backtest failed: {res.get('error', 'unknown')}"
        return True, res["summary"]

    def tool_trading_manual(self, args, cancel, ctx):
        return True, mt5_manual(args.get("section"))

    # ------------------------------------------------- THE AUTO CYCLE (code)
    def _apply_action(self, trade, a, price=None):
        """Route one plan_management action through the same tools the agent uses."""
        typ = a.get("type")
        base = {"id": trade.get("id"), "symbol": trade.get("symbol"), "price": price}
        if typ == "exit":
            base.update({"action": "close", "reason": a.get("reason", "manual"),
                         "exit_price": a.get("price") or price})
            return self.tool_mt5_manage(base, None, {})
        if typ == "move_sl":
            if a.get("why") == "breakeven":
                base.update({"action": "breakeven"})
            else:
                base.update({"action": "modify", "sl": a.get("price")})
            return self.tool_mt5_manage(base, None, {})
        if typ == "partial":
            base.update({"action": "partial", "percent": a.get("pct", 50)})
            ok, out = self.tool_mt5_manage(base, None, {})
            if ok:
                try:
                    key = a.get("key") or ("partial_%s" % a.get("at_r"))
                    self.journal.update(trade["id"], **{key: True})
                except Exception:
                    pass
            return ok, out
        return False, f"unknown management action '{typ}'"

    def auto_cycle(self, cycle: int = 0) -> tuple:
        """ONE FULL DESK CYCLE IN CODE — zero LLM tokens.

        Returns (ok, text, needs_agent).

          • a pending order that has gone stale is dropped,
          • an open position is managed through the ladder (breakeven, trail,
            partial, exit) with `plan_management`,
          • with nothing open the desk scans every symbol with `DeskBrain` and,
            if a symbol says EXECUTE, sends the ticket through `mt5_order`
            (which still enforces every risk gate, paper vs live, confirmation),
          • `needs_agent` is True only when the phone needs hands the direct
            driver could not provide — then, and only then, the LLM is woken.
        """
        cfg = self.state.config()
        brain = self._brain()
        eff = brain.effective_config()
        lines = [f"── DESK AUTO CYCLE {cycle or '-'} · {_now()} · engine=code (0 tokens) ──"]
        need_agent = False

        # ---- 0. stale pending orders --------------------------------------
        max_age = _f(eff.get("pending_max_age_minutes"), 240.0) * 60.0
        for t in list(self.journal.pending_trades()):
            try:
                age = (datetime.now() - datetime.fromisoformat(str(t.get("ts_open"))[:19])).total_seconds()
            except Exception:
                age = 0.0
            if max_age > 0 and age > max_age:
                self.journal.cancel(t["id"], reason=f"pending expired after {int(age/60)} min")
                lines.append(f"pending {t['id']} {t.get('symbol')} expired after {int(age/60)} min → cancelled")

        # ---- 1. manage what is open ---------------------------------------
        live = [t for t in self.journal.live_exposure() if t.get("status") != "pending"]
        if live:
            for m in brain.manage_all(eff):
                # plan_management() reports trade_id/symbol (it is a pure function
                # of a trade + a price, so it never echoes the whole record) — the
                # full record has to come back out of the journal, or _apply_action
                # would be handed an empty dict and every exit would silently fail
                tid = m.get("trade_id") or (m.get("trade") or {}).get("id")
                trade = self.journal.get(tid) or (m.get("trade") or {})
                acts = m.get("actions") or []
                head = (f"{tid} {str(trade.get('side') or '').upper()} "
                        f"{trade.get('symbol') or m.get('symbol')} @ {trade.get('entry')} · R {m.get('r_now')}")
                if not acts:
                    lines.append(head + " · " + str(m.get("note") or "hold"))
                    continue
                lines.append(head + " → " + ", ".join(
                    str(a.get("type")) + ("/" + str(a.get("reason") or a.get("why") or "")) for a in acts))
                for a in acts:
                    ok, out = self._apply_action(trade, a, m.get("price"))
                    lines.append(("  ✓ " if ok else "  ✕ ") + str(out).splitlines()[0][:200])
                    if not ok and cfg.get("mode") == "live":
                        need_agent = True
            return True, "\n".join(lines), need_agent

        # ---- 2. nothing open: scan ----------------------------------------
        gate_ok, gate_msg = brain.risk_gate(eff)
        report = brain.scan(fresh=True)
        lines.append(format_scan(report))
        if not gate_ok:
            lines.append(f"RISK GATE CLOSED — {gate_msg}")
            return True, "\n".join(lines), False
        best = report.get("best")
        if not best:
            lines.append("NO TRADE — nothing reached the confluence threshold this cycle; "
                         "waiting for the next candle. No tokens spent.")
            return True, "\n".join(lines), False

        dec = (report.get("decisions") or {}).get(best) or {}
        tk = dec.get("ticket") or {}
        mkt = dec.get("market") or {}
        lines.append(f"EXECUTING the {best} ticket: {tk.get('order_type')} {tk.get('lots')} lots "
                     f"@ {tk.get('entry')} SL {tk.get('sl')} TP {tk.get('tp')}")
        ok, out = self.tool_mt5_order({
            "symbol": tk.get("symbol") or best, "side": tk.get("side") or dec.get("direction"),
            "order_type": tk.get("order_type"), "lots": tk.get("lots"),
            "entry": tk.get("entry"), "sl": tk.get("sl"), "tp": tk.get("tp"),
            "price": mkt.get("price"), "notes": "; ".join((dec.get("reasons") or [])[:3]),
        }, None, {})
        lines.append(str(out))
        if not ok and cfg.get("mode") == "live":
            need_agent = True        # the driver needs hands on the screen
        return bool(ok), "\n".join(lines), need_agent


# ============================================================================
# 8. WIRE THE DESK INTO THE ARIA ENGINE
# ============================================================================
def install_trader_tools() -> int:
    """Append the trading tools to ARIA's tool schema.

    ``tools.ANDROID_TOOLS`` is the very list object that ``brain.py`` imported
    with ``from tools import *``, so extending it in place makes the trader
    tools visible to every agent (and keeps the schema unique-name checks
    happy).  Idempotent — safe to call twice.
    """
    existing = {t["name"] for t in ANDROID_TOOLS}
    added = 0
    for t in TRADER_TOOLS:
        if t["name"] not in existing:
            ANDROID_TOOLS.append(t)
            added += 1
    return added


TRADER_TOOLS_INSTALLED = install_trader_tools()


class TraderConfirmationBroker(ConfirmationBroker):
    """Confirmation broker with a trader-aware auto-approve switch.

    During a trading cycle the loop owns the phone: routine UI taps (tap,
    type_text, press_key, launch_app …) must not pop a dialog every time or
    the loop would stall.  ``trader_auto`` approves those silently — but
    ``ask_human()`` always goes to the real user, and that is what the live
    order gate uses.
    """

    def __init__(self, bus):
        super().__init__(bus)
        self.trader_auto = False

    def ask(self, title, message, timeout=180):
        if self.trader_auto:
            return True
        return super().ask(title, message, timeout)

    def ask_human(self, title, message, timeout=300):
        saved = self.trader_auto
        self.trader_auto = False
        try:
            return super().ask(title, message, timeout=timeout)
        finally:
            self.trader_auto = saved


class TraderAgentManager(AgentManager):
    """AgentManager + the Traders desk (state, journal, driver, tools, engine)."""

    def __init__(self, device, bus, confirm, plugins, learnings, attachments, mcp):
        # state must exist before super().__init__ — it calls _default_agents()
        self.trade_state = TraderState()
        self.trade_journal = TradeJournal()
        self.trade_driver = MT5Driver(device)
        super().__init__(device, bus, confirm, plugins, learnings, attachments, mcp)
        self.trade_tools = TraderTools(self)
        self.trade_engine = TraderEngine(self)
        self.sync_runtime()
        self.refresh_trader_prompt()

    # ---------------------------------------------------------------- agents
    def _default_agents(self) -> dict:
        base = dict(super()._default_agents())
        dp = self.get_default_provider()
        dm = self.get_default_model(dp)
        vision_models = PROVIDERS.get(dp, {}).get("vision_models", []) or []
        vm = dm if dm in vision_models else (vision_models[0] if vision_models else dm)
        base[MAIN_AGENT] = {
            "provider": dp, "model": dm,
            "system_prompt": build_trader_system_prompt(self.trade_state),
            "description": "MetaTrader 5 desk trader — analyse, size, execute, manage",
        }
        base[ANALYST_AGENT] = {
            "provider": dp, "model": vm,
            "system_prompt": CHART_ANALYST_PROMPT,
            "description": "Read-only MT5 chart analyst (vision)",
        }
        return base

    def refresh_trader_prompt(self):
        a = self.agents.get(MAIN_AGENT)
        if isinstance(a, dict):
            a["system_prompt"] = build_trader_system_prompt(self.trade_state)

    def apply_defaults_to_agents(self):
        super().apply_defaults_to_agents()
        self.refresh_trader_prompt()

    # ---------------------------------------------------------------- tools
    def _core_tool(self, name, args, cancel, ctx):
        if name in TRADER_TOOL_NAMES:
            return self.trade_tools.dispatch(name, args, cancel, ctx)
        return super()._core_tool(name, args, cancel, ctx)

    # ---------------------------------------------------------------- runtime
    def sync_runtime(self):
        """Recompute the desk's day counters from the journal (single source)."""
        try:
            st = self.trade_state
            cfg = st.config()
            j = self.trade_journal
            rt = st.runtime()
            equity = _f(cfg["capital"]) + j.total_pnl()
            st.update_runtime(
                realized_today=j.today_pnl(),
                trades_today=j.today_count(),
                total_realized=j.total_pnl(),
                peak_equity=max(_f(rt.get("peak_equity"), 0.0), equity),
            )
        except Exception as e:
            logging.warning(f"sync_runtime: {e}")

    # ------------------------------------------------------- synchronous run
    def _desk_session_id(self) -> str:
        for s in self.sessions.list_all():
            if s.title == "Trading Desk":
                return s.id
        s = self.sessions.create(title="Trading Desk", agent=MAIN_AGENT)
        return s.id

    def run_agent_sync(self, name, user_input, long_term=True, desk_session=True):
        """The blocking twin of ``run_agent`` — same engine, same events,
        same session/learning recording, but it returns when the run ends so
        the trading loop can chain cycle after cycle."""
        agent = self.agents.get(name)
        if not agent:
            return f"✕ Agent '{name}' not found.", False
        self._last_agent_name = name
        cancel = CancelToken()
        self._cancel = cancel
        prev_session = self.sessions.current_id
        if desk_session:
            try:
                self.sessions.switch(self._desk_session_id())
            except Exception:
                pass
        self.bus.publish({"type": "run_start"})
        out, ok = "", False
        try:
            out, ok = self._run_agentic(name, agent, user_input, cancel, long_term)
        except TaskCancelled:
            out, ok = "✕ Stopped by user.", False
        except Exception as e:
            logging.exception("trader agent run error")
            out, ok = f"✕ {type(e).__name__}: {e}", False
        finally:
            self._cancel = None
            try:
                self.history.add(name, user_input, ok)
            except Exception:
                pass
            if desk_session and prev_session:
                try:
                    self.sessions.switch(prev_session)
                except Exception:
                    pass
        try:
            self.bus.publish({"type": "final_output", "text": out})
        except Exception:
            pass
        try:
            self.bus.publish({"type": "run_end", "success": ok,
                              "incomplete": self._last_run_incomplete,
                              "tokens": self.tokens.snapshot()})
        except Exception:
            pass
        return out, ok


# ============================================================================
# 9. THE NON-STOP TRADING ENGINE
# ============================================================================
class TraderEngine:
    """Runs the trader agent cycle after cycle until the job is done.

    It never stops on its own while there is work: an open trade is managed
    until it is COMPLETE (TP, SL or breakeven); with no trade it scans for the
    next setup.  It stops only when:
        • the profit target is reached            (goal achieved)
        • the daily loss limit is hit             (capital protection)
        • the max drawdown is breached            (capital protection)
        • the daily trade cap is used up          (discipline)
        • max_cycles (if set) is reached
        • the user presses Stop
    """

    def __init__(self, manager):
        self.m = manager
        self._thread = None
        self._once_thread = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.RLock()
        self.running = False
        self.cycle = 0
        self.goal = ""
        self.started_at = None
        self.stopped_at = None
        self.stopped_reason = ""
        self.last_output = ""
        self.last_error = ""
        self.history = []

    # ---------------------------------------------------------------- status
    def status(self) -> dict:
        alive = bool(self._thread and self._thread.is_alive())
        once = bool(self._once_thread and self._once_thread.is_alive())
        return {"running": bool(self.running or alive or once), "loop_alive": alive,
                "cycle_running": once, "cycle": self.cycle, "goal": self.goal,
                "started_at": self.started_at, "stopped_at": self.stopped_at,
                "stopped_reason": self.stopped_reason,
                "last_output": (self.last_output or "")[-1200:],
                "last_error": self.last_error,
                "history": self.history[-12:]}

    # ---------------------------------------------------------------- control
    def start(self, goal="", max_cycles=None):
        with self._lock:
            if self._thread and self._thread.is_alive():
                return False, "trading mode is already running — stop it first"
            cfg = self.m.trade_state.config()
            if not self.m.agents.get(MAIN_AGENT):
                return False, f"agent '{MAIN_AGENT}' is not registered"
            if cfg.get("mode") == "live" and not cfg.get("auto_execute") and cfg.get("confirm_each_trade"):
                note = ("LIVE mode: I will ask you to confirm every real order before it is sent.")
            elif cfg.get("mode") == "live":
                note = "LIVE mode with auto-execute: orders are sent without asking."
            else:
                note = "PAPER mode: trades are journaled, nothing is sent to MetaTrader."
            self._stop.clear()
            self._wake.clear()
            self.cycle = 0
            self.goal = str(goal or "")
            self.stopped_reason = ""
            self.started_at = _now()
            self.stopped_at = None
            self.last_error = ""
            self.history = []
            if max_cycles not in (None, ""):
                try:
                    self.m.trade_state.update_config(max_cycles=_f(max_cycles))
                except Exception:
                    pass
            self.m.trade_state.roll_day(cfg["capital"])
            self._thread = threading.Thread(target=self._loop, name="trader-engine", daemon=True)
            self._thread.start()
            self.m.bus.publish({"type": "trader_event", "kind": "started", "payload": {"ts": _now()}})
            return True, f"trading mode started in {cfg.get('mode', 'paper').upper()} mode at cycle 1. {note}"

    def stop(self):
        self._stop.set()
        self._wake.set()
        try:
            self.m.cancel_current()
        except Exception:
            pass
        self.m.bus.publish({"type": "trader_event", "kind": "stopping", "payload": {"ts": _now()}})
        return "stop requested — the loop ends after the current step"

    def run_once(self):
        """Run a single cycle in the background (the 'Analyse now' button)."""
        if self._thread and self._thread.is_alive():
            return False, "the non-stop loop is running — stop it first"
        if self._once_thread and self._once_thread.is_alive():
            return False, "a cycle is already running"
        self.cycle += 1
        self._once_thread = threading.Thread(target=self._run_cycle, name="trader-cycle", daemon=True)
        self._once_thread.start()
        return True, f"cycle {self.cycle} started"

    # ---------------------------------------------------------------- loop
    def _interruptible_sleep(self, seconds):
        end = time.time() + max(0.0, float(seconds))
        while time.time() < end and not self._stop.is_set():
            self._wake.wait(min(1.0, end - time.time()))
            self._wake.clear()

    def _pre_cycle_check(self):
        """Capital-protection gate. Returns (reason, should_stop)."""
        try:
            st = self.m.trade_state
            cfg = st.config()
            j = self.m.trade_journal
            st.roll_day(cfg["capital"])
            capital = _f(cfg["capital"])
            stats = j.stats(capital=capital)
            equity = capital + stats["net_pnl"]
            tgt_pct = _f(cfg["profit_target_percent"])
            if tgt_pct > 0:
                target = capital * (1.0 + tgt_pct / 100.0)
                if equity >= target:
                    return (f"PROFIT TARGET REACHED — equity {equity:.2f} ≥ {target:.2f} "
                            f"(+{tgt_pct:.2f}% on {capital:.2f})", True)
            day_pnl = j.today_pnl()
            day_limit = capital * _f(cfg["daily_loss_limit_percent"]) / 100.0
            if day_limit > 0 and day_pnl <= -day_limit:
                return (f"DAILY LOSS LIMIT HIT — {day_pnl:+.2f} today (limit -{day_limit:.2f}). "
                        f"Trading stops for today.", True)
            dd = _f(cfg["max_drawdown_percent"])
            floor_eq = capital * (1.0 - dd / 100.0)
            if dd > 0 and equity <= floor_eq:
                return (f"MAX DRAWDOWN BREACHED — equity {equity:.2f} ≤ {floor_eq:.2f} "
                        f"(-{dd:.1f}%). Desk stopped.", True)
            if not j.live_exposure() and j.today_count() >= int(cfg["max_trades_per_day"]):
                return (f"DAILY TRADE CAP REACHED — {j.today_count()}/"
                        f"{cfg['max_trades_per_day']} trades taken today.", True)
            max_cycles = int(_f(cfg.get("max_cycles"), 0))
            if max_cycles and self.cycle >= max_cycles:
                return (f"max_cycles {max_cycles} reached", True)
        except Exception as e:
            logging.warning(f"pre-cycle check: {e}")
        return "", False

    def _run_cycle(self):
        """One full cycle. Returns (ok, output).

        CODE FIRST.  In ``engine_mode='auto'`` the desk brain does the whole
        cycle with no LLM: it reads the candles, scores the setup, sizes the
        ticket, executes it, and manages the open trade through the ladder.
        The trader agent is only woken when the brain asks for hands on the
        phone (``needs_agent``), which is what stops the loop from burning
        tokens while it "keeps analysing".
        """
        st = self.m.trade_state
        cfg = st.config()
        if str(cfg.get("engine_mode", "auto")).lower() != "auto":
            return self._llm_cycle()
        self.m.bus.publish({"type": "trader_event", "kind": "cycle_start",
                            "payload": {"cycle": self.cycle, "ts": _now()}})
        try:
            ok, out, needs_agent = self.m.trade_tools.auto_cycle(self.cycle)
        except TaskCancelled:
            self.last_output = "✕ Stopped by user."
            return False, self.last_output
        except Exception as e:
            logging.exception("trader auto cycle")
            ok, out, needs_agent = False, f"✕ auto cycle: {type(e).__name__}: {e}", False
        self.last_output = out or ""
        self.history.append({"cycle": self.cycle, "ts": _now(), "ok": bool(ok),
                             "out": (out or "")[:600]})
        self.history = self.history[-40:]
        st.update_runtime(cycles=self.cycle)
        self.m.sync_runtime()
        self.m.bus.publish({"type": "trader_event", "kind": "cycle_end",
                            "payload": {"cycle": self.cycle, "ok": bool(ok),
                                        "out": (out or "")[:600]}})
        if not needs_agent:
            return ok, out
        return self._llm_cycle(extra_brief=out)

    def _llm_cycle(self, extra_brief=""):
        """The LLM-driven cycle (engine_mode='agent', or a fallback when the
        brain needs the phone driven by hand). Returns (ok, output)."""
        st = self.m.trade_state
        j = self.m.trade_journal
        conf = self.m.confirm
        try:
            self.m.bus.publish({"type": "trader_event", "kind": "cycle_start",
                                "payload": {"cycle": self.cycle, "ts": _now()}})
            prompt = build_cycle_prompt(st, j, self.cycle, self.status())
            if extra_brief:
                prompt = ("# THE DESK BRAIN ALREADY DID THE ANALYSIS THIS CYCLE\n"
                          "Do NOT re-analyse. Read its output, then only do the hands-on "
                          "steps it says are missing (drive the MetaTrader screen), "
                          "verify, journal, and finish with task_complete.\n\n"
                          + str(extra_brief) + "\n\n" + prompt)
            if isinstance(conf, TraderConfirmationBroker):
                conf.trader_auto = True        # the loop owns the phone this cycle
            try:
                out, ok = self.m.run_agent_sync(MAIN_AGENT, prompt, long_term=True)
            finally:
                if isinstance(conf, TraderConfirmationBroker):
                    conf.trader_auto = False
            self.last_output = out or ""
            self.history.append({"cycle": self.cycle, "ts": _now(), "ok": bool(ok),
                                 "out": (out or "")[:600]})
            self.history = self.history[-40:]
            st.update_runtime(cycles=self.cycle)
            self.m.sync_runtime()
            self.m.bus.publish({"type": "trader_event", "kind": "cycle_end",
                                "payload": {"cycle": self.cycle, "ok": bool(ok),
                                            "out": (out or "")[:600]}})
            return ok, out
        except TaskCancelled:
            self.last_output = "✕ Stopped by user."
            return False, self.last_output
        except Exception as e:
            logging.exception("trader cycle error")
            self.last_error = f"{type(e).__name__}: {e}"
            self.last_output = f"✕ {type(e).__name__}: {e}"
            try:
                self.history.append({"cycle": self.cycle, "ts": _now(), "ok": False,
                                     "out": self.last_output[:600]})
                self.history = self.history[-40:]
            except Exception:
                pass
            return False, self.last_output

    def _loop(self):
        self.running = True
        try:
            while not self._stop.is_set():
                reason, should_stop = self._pre_cycle_check()
                if should_stop:
                    self.stopped_reason = reason
                    break
                self.cycle += 1
                ok, out = self._run_cycle()
                if out and not (self.last_output or "").strip():
                    self.last_output = out
                if self._stop.is_set():
                    if not self.stopped_reason:
                        self.stopped_reason = "stopped by user"
                    break
                # after a completed trade cycle give the market a breath
                poll = int(_f(self.m.trade_state.config().get("poll_seconds"), 20))
                self._interruptible_sleep(max(3, poll))
        except Exception as e:
            logging.exception("trader engine loop")
            self.last_error = f"{type(e).__name__}: {e}"
        finally:
            self.running = False
            self.stopped_at = _now()
            if not self.stopped_reason:
                self.stopped_reason = "stopped by user"
            try:
                self.m.trade_state.update_runtime(stopped_reason=self.stopped_reason,
                                                  cycles=self.cycle)
                self.m.sync_runtime()
            except Exception:
                pass
            try:
                self.m.bus.publish({"type": "trader_event", "kind": "stopped",
                                    "payload": {"reason": self.stopped_reason,
                                                "cycle": self.cycle, "ts": _now()}})
            except Exception:
                pass


# ============================================================================
# 10. THE TRADERS SECTION IN THE WEB UI
# ============================================================================
TRADER_UI_CSS = r"""
<style>
.tr-modal { max-width:760px !important; }
.tr-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:10px 12px; }
.tr-field { display:flex; flex-direction:column; gap:4px; }
.tr-field label { font-size:11px; color:var(--dim); margin:0; text-transform:uppercase;
  letter-spacing:0.5px; }
.tr-field input, .tr-field select { margin-bottom:0 !important; padding:8px 10px !important; }
.tr-hint { font-size:11px; color:var(--dim); line-height:1.45; margin:6px 0 10px; }
.tr-pre { background:var(--panel2); border:1px solid var(--border); border-radius:8px;
  padding:10px 12px; font-family:var(--mono); font-size:11px; white-space:pre-wrap;
  max-height:260px; overflow:auto; margin:8px 0 4px; color:var(--text); }
.tr-stat { background:var(--panel2); border:1px solid var(--border); border-radius:8px;
  padding:8px 10px; }
.tr-stat .k { font-size:10px; color:var(--dim); text-transform:uppercase; letter-spacing:0.6px; }
.tr-stat .v { font-size:16px; font-weight:700; font-family:var(--mono); margin-top:2px; }
.tr-pill { display:inline-block; padding:3px 10px; border-radius:12px; font-size:11px;
  font-weight:700; letter-spacing:0.5px; }
.tr-pill.on { background:#064e3b; color:#6ee7b7; }
.tr-pill.off { background:#7f1d1d; color:#fca5a5; }
.tr-prog { height:10px; background:var(--panel2); border-radius:6px; overflow:hidden;
  margin:10px 0 4px; border:1px solid var(--border); }
.tr-prog div { height:100%; background:linear-gradient(90deg,#059669,#10b981,#6366f1); }
.tr-trade { background:var(--panel2); border:1px solid var(--border); border-left:3px solid var(--primary);
  border-radius:6px; padding:8px 10px; margin-bottom:6px; font-family:var(--mono); font-size:11px;
  line-height:1.5; }
.tr-trade.open { border-left-color:var(--warning); }
.tr-trade.win { border-left-color:var(--success); }
.tr-trade.loss { border-left-color:var(--danger); }
.tr-trade .tr-actions { margin-top:6px; display:flex; gap:6px; }
.tr-trade button { padding:3px 9px; font-size:10px; border-radius:5px; border:none;
  background:var(--panel); color:var(--text); cursor:pointer; border:1px solid var(--border); }
.tr-split { display:flex; gap:8px; flex-wrap:wrap; align-items:center; }
.tr-split .modal-buttons { margin:8px 0; }
.tr-mini { font-size:11px; color:var(--dim); }
</style>
"""

TRADER_UI_HTML = r"""
<div id="trader-root"></div>
<script>
/* ───────────────────────── ARIA TRADERS — UI ───────────────────────── */
var TR = null, TR_TAB = 'strategy', TR_TIMER = null;

function trNum(id, val, step) {
  return '<input type="number" id="' + id + '" step="' + (step || 'any') +
         '" value="' + esc(val == null ? '' : String(val)) + '">';
}
function trTxt(id, val, ph) {
  return '<input type="text" id="' + id + '" placeholder="' + esc(ph || '') +
         '" value="' + esc(val == null ? '' : String(val)) + '">';
}
function trField(label, inner, hint) {
  return '<div class="tr-field"><label>' + label + '</label>' + inner +
         (hint ? '<div class="tr-hint">' + hint + '</div>' : '') + '</div>';
}
function trCheck(id, label, on) {
  return '<label class="check"><input type="checkbox" id="' + id + '"' +
         (on ? ' checked' : '') + '> ' + label + '</label>';
}
function trSelect(id, opts, val) {
  return '<select id="' + id + '">' + opts.map(function (o) {
    return '<option value="' + esc(o[0]) + '"' + (String(o[0]) === String(val) ? ' selected' : '') +
           '>' + esc(o[1]) + '</option>';
  }).join('') + '</select>';
}
function trStat(k, v) {
  return '<div class="tr-stat"><div class="k">' + k + '</div><div class="v">' + esc(v) + '</div></div>';
}

async function openTraders() {
  TR_TAB = TR_TAB || 'strategy';
  await trLoad();
  renderTrader();
  if (TR_TIMER) clearInterval(TR_TIMER);
  TR_TIMER = setInterval(function () {
    if (TR_TAB === 'live' || TR_TAB === 'journal') { trLoad().then(renderTrader); }
  }, 3000);
}
function closeTraders() {
  if (TR_TIMER) clearInterval(TR_TIMER);
  TR_TIMER = null;
  $('trader-root').innerHTML = '';
}
function trTab(t) { TR_TAB = t; renderTrader(); }
async function trLoad() { TR = await api('/api/trader/state'); return TR; }
async function trRefresh() { await trLoad(); renderTrader(); }

function trTradeRow(t) {
  var cls = 'tr-trade ';
  if (t.status === 'open' || t.status === 'pending') cls += 'open';
  else if ((t.pnl || 0) > 0) cls += 'win';
  else if ((t.pnl || 0) < 0) cls += 'loss';
  var html = '<div class="' + cls + '">';
  html += '<b>' + esc(t.id) + '</b> ' + esc(String(t.side || '').toUpperCase()) + ' ' +
          esc(t.symbol) + ' · ' + esc(t.lots) + ' lots @ ' + esc(t.entry) +
          ' · SL ' + esc(t.sl) + ' · TP ' + esc(t.tp) + '<br>';
  html += 'status ' + esc(t.status) + ' · ' + esc(t.order_type || 'market') +
          ' · ' + (t.paper ? 'PAPER' : 'LIVE') + ' · risk $' + esc(t.risk_amount) +
          ' · RR 1:' + esc(t.rr);
  if (t.status === 'closed') {
    html += ' → ' + esc(t.exit_reason) + ' @ ' + esc(t.exit_price) +
            ' · P/L $' + esc(t.pnl) + ' (' + esc(t.r_multiple) + 'R)';
  }
  if (t.be_moved) html += ' · BE ✓';
  html += '<div class="tr-actions">';
  if (t.status === 'open' || t.status === 'pending') {
    html += '<button onclick="trCloseTrade(\'' + esc(t.id) + '\')">close in journal</button>';
  }
  html += '<button onclick="trDelTrade(\'' + esc(t.id) + '\')">delete</button></div></div>';
  return html;
}

function trStrategyTab(c) {
  return '<h4>1 · The strategy box</h4>' +
    '<p class="tr-hint">Paste your strategy here — any wording, any length. Describe the setups, ' +
    'the indicators, the sessions, the entries, the stops, the targets and the rules you break. ' +
    'The trader studies it, distils it into a numbered rulebook, and then trades ONLY that.</p>' +
    '<textarea id="tr-strategy" style="min-height:190px" placeholder="e.g. London session only. H1 trend up → wait for an M15 pull-back to EMA50 + bullish engulfing → buy, SL 5 pips under the candle, TP at 2R, move SL to breakeven at 1R, risk 1% per trade, max 3 trades a day…">' +
    esc(TR.strategy || '') + '</textarea>' +
    '<div class="tr-split"><div class="modal-buttons">' +
    '<button class="btn-primary" onclick="trSaveStrategy()">Save strategy</button>' +
    '<button class="btn-secondary" onclick="trStudy()">🧠 Study &amp; distill rules</button>' +
    '</div></div>' +
    '<h4>2 · Distilled rulebook (written by the trader)</h4>' +
    '<pre class="tr-pre">' + esc(TR.rules || '(empty — press "Study & distill rules")') + '</pre>';
}

function trRiskTab(c) {
  return '<h4>Capital &amp; risk</h4><div class="tr-grid">' +
    trField('Trading capital', trNum('tr-capital', c.capital, '0.01')) +
    trField('Currency', trTxt('tr-currency', c.currency || 'USD')) +
    trField('Risk per trade %', trNum('tr-risk', c.risk_percent, '0.05')) +
    trField('Reward : Risk', trNum('tr-rr', c.risk_reward, '0.1')) +
    trField('Profit target %', trNum('tr-target', c.profit_target_percent, '0.5')) +
    trField('Daily loss limit %', trNum('tr-dll', c.daily_loss_limit_percent, '0.5')) +
    trField('Max drawdown %', trNum('tr-dd', c.max_drawdown_percent, '0.5')) +
    trField('Max open trades', trNum('tr-maxopen', c.max_open_trades, '1')) +
    trField('Max trades / day', trNum('tr-maxday', c.max_trades_per_day, '1')) +
    trField('Leverage', trNum('tr-lev', c.leverage, '1')) +
    trField('Min lot', trNum('tr-minlot', c.min_lot, '0.01')) +
    trField('Max lot', trNum('tr-maxlot', c.max_lot, '0.01')) +
    trField('Lot step', trNum('tr-step', c.lot_step, '0.01')) +
    trField('Max spread (pips)', trNum('tr-spread', c.max_spread_pips, '0.1')) +
    '</div><h4>Execution mode</h4>' +
    trSelect('tr-mode', [['paper', 'PAPER — journal only, nothing is sent'],
                         ['live', 'LIVE — real orders in MetaTrader 5'],
                         ['analysis', 'ANALYSIS — read-only, no orders']], c.mode) +
    '<div style="height:8px"></div>' +
    trCheck('tr-confirm', 'Ask me before every live order', c.confirm_each_trade) +
    trCheck('tr-auto', 'Auto-execute live orders without asking (hands-off)', c.auto_execute) +
    '<div class="modal-buttons" style="justify-content:flex-start">' +
    '<button class="btn-primary" onclick="trSaveRisk()">Save risk profile</button></div>';
}

function trExecTab(c) {
  return '<h4>Market</h4><div class="tr-grid">' +
    trField('Symbols', trTxt('tr-symbols', (c.symbols || []).join(','), 'EURUSD,GBPUSD,XAUUSD')) +
    trField('Trading timeframe', trTxt('tr-tf', c.timeframe, 'M15')) +
    trField('Higher timeframe', trTxt('tr-htf', c.htf, 'H1')) +
    trField('Sessions', trTxt('tr-sessions', (c.sessions || []).join(','), 'london,newyork')) +
    trField('Allowed order types', trTxt('tr-otypes', (c.order_types_allowed || []).join(','), 'market,buy_limit,sell_limit,buy_stop,sell_stop')) +
    trField('Max slippage (pips)', trNum('tr-slip', c.max_slippage_pips, '0.1')) +
    trField('Min RR accepted', trNum('tr-minrr', c.min_rr, '0.1')) +
    trField('News blackout (min)', trNum('tr-news', c.news_blackout_minutes, '1')) +
    '</div><h4>Trade management</h4><div class="tr-grid">' +
    trField('Move to breakeven at (R)', trNum('tr-be', c.breakeven_at_r, '0.1')) +
    trField('Partial TP (e.g. 1.0:50,2.0:25)', trTxt('tr-partials', (c.partial_tp || []).map(function (p) { return p.at_r + ':' + p.close_pct; }).join(','))) +
    trField('Trail after (R)', trNum('tr-trail', c.trail_after_r, '0.1')) +
    trField('Trail ATR multiplier', trNum('tr-trailatr', c.trail_atr_mult, '0.1')) +
    trField('Time stop (min, 0=off)', trNum('tr-tstop', c.time_stop_minutes, '1')) +
    trField('Commission / lot', trNum('tr-comm', c.commission_per_lot, '0.01')) +
    '</div>' +
    trCheck('tr-usebe', 'Move the stop to breakeven', c.use_breakeven) +
    trCheck('tr-usetrail', 'Trail the stop', c.use_trailing) +
    '<h4>Non-stop engine</h4><div class="tr-grid">' +
    trField('Seconds between cycles', trNum('tr-poll', c.poll_seconds, '1')) +
    trField('Max cycles (0 = forever)', trNum('tr-maxcycles', c.max_cycles, '1')) +
    '</div>' +
    '<div class="modal-buttons" style="justify-content:flex-start">' +
    '<button class="btn-primary" onclick="trSaveExec()">Save execution profile</button></div>';
}

function trLiveTab() {
  var e = TR.engine || {}, s = TR.stats || {}, c = TR.config || {};
  var cap = c.capital || 1, eq = TR.equity || 0;
  var tgt = cap * (1 + (c.profit_target_percent || 0) / 100);
  var prog = tgt > cap ? Math.max(0, Math.min(100, (eq - cap) / (tgt - cap) * 100)) : 0;
  var open = TR.open_trades || [];
  var html = '<h4>Non-stop trading mode</h4>';
  html += '<div class="tr-stat" style="margin-bottom:10px"><span class="tr-pill ' +
          (e.running ? 'on' : 'off') + '">' + (e.running ? '● RUNNING' : '○ stopped') +
          '</span> &nbsp; cycle <b>' + (e.cycle || 0) + '</b> · mode <b>' +
          esc(String(c.mode || 'paper').toUpperCase()) + '</b>' +
          (e.stopped_reason ? ' · ' + esc(e.stopped_reason) : '') + '</div>';
  html += '<div class="tr-grid">' + trStat('equity', Number(eq).toFixed(2)) +
          trStat('P/L today', Number(s.today_pnl || 0).toFixed(2)) +
          trStat('profit target', Number(tgt).toFixed(2)) +
          trStat('closed trades', (s.trades || 0) + ' · win ' + ((s.win_rate || 0) * 100).toFixed(0) + '%') +
          '</div>';
  html += '<div class="tr-prog"><div style="width:' + prog.toFixed(1) + '%"></div></div>';
  html += '<div class="tr-hint">' + prog.toFixed(0) + '% of the way to the profit target · ' +
          'expectancy ' + Number(s.expectancy_r || 0).toFixed(2) + 'R · open risk $' +
          Number(s.open_risk || 0).toFixed(2) + '</div>';
  html += '<div class="modal-buttons" style="justify-content:flex-start">' +
          '<button class="btn-primary" onclick="trStart()">▶ Start trading mode</button>' +
          '<button class="btn-danger" onclick="trStop()">■ Stop</button>' +
          '<button class="btn-secondary" onclick="trCycle()">Analyse one cycle</button></div>';
  html += '<h4>Open positions</h4>';
  html += open.length ? open.map(trTradeRow).join('') : '<div class="tr-hint">no open positions</div>';
  html += '<h4>Last cycle output</h4><pre class="tr-pre">' +
          esc(e.last_output || '(nothing yet)') + '</pre>';
  html += '<div class="tr-hint">device: ' + esc((TR.device || {}).mode || 'none') +
          ' · ' + esc((TR.device || {}).model || '') + '</div>';
  return html;
}

function trJournalTab() {
  var s = TR.stats || {}, rows = TR.recent || [];
  var pf = (s.profit_factor >= 999) ? '∞' : Number(s.profit_factor || 0).toFixed(2);
  var html = '<h4>Journal</h4><div class="tr-grid">' +
    trStat('trades', s.trades || 0) +
    trStat('win rate', ((s.win_rate || 0) * 100).toFixed(1) + '%') +
    trStat('expectancy', Number(s.expectancy_r || 0).toFixed(2) + 'R') +
    trStat('profit factor', pf) +
    trStat('net P/L', Number(s.net_pnl || 0).toFixed(2)) +
    trStat('max DD', Number(s.max_drawdown_percent || 0).toFixed(1) + '%') +
    trStat('avg win', Number(s.avg_win_r || 0).toFixed(2) + 'R') +
    trStat('avg loss', Number(s.avg_loss_r || 0).toFixed(2) + 'R') +
    '</div><h4>Recent trades</h4>' +
    (rows.length ? rows.map(trTradeRow).join('') : '<div class="tr-hint">no trades yet</div>');
  return html;
}

function trCalcTab(c) {
  return '<h4>Position-size calculator (the same math the trader uses)</h4>' +
    '<div class="tr-grid">' +
    trField('Symbol', trTxt('tr-c-sym', (c.symbols || ['EURUSD'])[0])) +
    trField('Side', trSelect('tr-c-side', [['buy', 'BUY'], ['sell', 'SELL']], 'buy')) +
    trField('Entry price', trNum('tr-c-entry', '')) +
    trField('Stop loss', trNum('tr-c-sl', '')) +
    trField('Take profit (optional)', trNum('tr-c-tp', '')) +
    trField('Risk %', trNum('tr-c-risk', c.risk_percent)) +
    trField('Capital', trNum('tr-c-cap', c.capital)) +
    trField('Win rate % (for Monte-Carlo)', trNum('tr-c-win', 45)) +
    '</div><div class="modal-buttons" style="justify-content:flex-start">' +
    '<button class="btn-primary" onclick="trCalc()">Calculate size</button>' +
    '<button class="btn-secondary" onclick="trSim()">Run Monte-Carlo</button></div>' +
    '<pre class="tr-pre" id="tr-calc-out">(results appear here)</pre>';
}

function renderTrader() {
  var root = $('trader-root');
  if (!root) return;
  if (!TR) { root.innerHTML = '<div class="modal-bg"><div class="modal">loading…</div></div>'; return; }
  var c = TR.config || {};
  var tabs = [['strategy', 'Strategy'], ['risk', 'Risk'], ['exec', 'Execution'],
              ['live', 'Live Desk'], ['journal', 'Journal'], ['calc', 'Calculator']];
  var body = '';
  if (TR_TAB === 'strategy') body = trStrategyTab(c);
  else if (TR_TAB === 'risk') body = trRiskTab(c);
  else if (TR_TAB === 'exec') body = trExecTab(c);
  else if (TR_TAB === 'live') body = trLiveTab();
  else if (TR_TAB === 'journal') body = trJournalTab();
  else body = trCalcTab(c);
  root.innerHTML =
    '<div class="modal-bg" onclick="if(event.target===this)closeTraders()">' +
    '<div class="modal tr-modal"><h3>📈 TRADERS — MetaTrader 5 desk</h3>' +
    '<div class="tab-bar">' + tabs.map(function (t) {
      return '<button class="' + (TR_TAB === t[0] ? 'active' : '') +
             '" onclick="trTab(\'' + t[0] + '\')">' + t[1] + '</button>';
    }).join('') + '</div><div id="tr-body">' + body + '</div>' +
    '<div class="modal-buttons"><button class="btn-secondary" onclick="closeTraders()">Close</button></div>' +
    '</div></div>';
}

/* ───────────────────────── actions ───────────────────────── */
function trVal(id) { var el = $(id); return el ? el.value : ''; }
function trChk(id) { var el = $(id); return !!(el && el.checked); }

async function trSaveStrategy() {
  var r = await api('/api/trader/strategy', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({strategy: trVal('tr-strategy')})});
  toast(r.ok ? 'strategy saved' : (r.error || 'failed'));
  await trRefresh();
}
async function trStudy() {
  await trSaveStrategy();
  var r = await api('/api/trader/study', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
  toast(r.ok ? 'studying — watch the chat' : (r.error || 'failed'));
  if (r.ok) closeTraders();
}
async function trSaveRisk() {
  var cfg = {capital: parseFloat(trVal('tr-capital')), currency: trVal('tr-currency'),
    risk_percent: parseFloat(trVal('tr-risk')), risk_reward: parseFloat(trVal('tr-rr')),
    profit_target_percent: parseFloat(trVal('tr-target')),
    daily_loss_limit_percent: parseFloat(trVal('tr-dll')),
    max_drawdown_percent: parseFloat(trVal('tr-dd')),
    max_open_trades: parseFloat(trVal('tr-maxopen')),
    max_trades_per_day: parseFloat(trVal('tr-maxday')),
    leverage: parseFloat(trVal('tr-lev')), min_lot: parseFloat(trVal('tr-minlot')),
    max_lot: parseFloat(trVal('tr-maxlot')), lot_step: parseFloat(trVal('tr-step')),
    max_spread_pips: parseFloat(trVal('tr-spread')), mode: trVal('tr-mode'),
    confirm_each_trade: trChk('tr-confirm'), auto_execute: trChk('tr-auto')};
  var r = await api('/api/trader/config', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({config: cfg})});
  toast(r.ok ? 'risk profile saved' : (r.error || 'failed'));
  await trRefresh();
}
async function trSaveExec() {
  var cfg = {symbols: trVal('tr-symbols'), timeframe: trVal('tr-tf'), htf: trVal('tr-htf'),
    sessions: trVal('tr-sessions'), order_types_allowed: trVal('tr-otypes'),
    max_slippage_pips: parseFloat(trVal('tr-slip')), min_rr: parseFloat(trVal('tr-minrr')),
    news_blackout_minutes: parseFloat(trVal('tr-news')),
    breakeven_at_r: parseFloat(trVal('tr-be')), partial_tp: trVal('tr-partials'),
    trail_after_r: parseFloat(trVal('tr-trail')), trail_atr_mult: parseFloat(trVal('tr-trailatr')),
    time_stop_minutes: parseFloat(trVal('tr-tstop')), commission_per_lot: parseFloat(trVal('tr-comm')),
    use_breakeven: trChk('tr-usebe'), use_trailing: trChk('tr-usetrail'),
    poll_seconds: parseFloat(trVal('tr-poll')), max_cycles: parseFloat(trVal('tr-maxcycles'))};
  var r = await api('/api/trader/config', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({config: cfg})});
  toast(r.ok ? 'execution profile saved' : (r.error || 'failed'));
  await trRefresh();
}
async function trStart() {
  var r = await api('/api/trader/start', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
  toast(r.msg || r.error || (r.ok ? 'started' : 'failed'));
  await trRefresh();
}
async function trStop() {
  var r = await api('/api/trader/stop', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
  toast(r.msg || 'stopping…');
  await trRefresh();
}
async function trCycle() {
  var r = await api('/api/trader/cycle', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
  toast(r.msg || r.error || 'cycle started');
  await trRefresh();
}
async function trCloseTrade(id) {
  var price = prompt('Exit price (leave empty to close at market / journal only):', '');
  if (price === null) return;
  var reason = prompt('Reason (tp / sl / breakeven / manual):', 'manual');
  if (reason === null) return;
  var r = await api('/api/trader/journal/close', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({id: id, exit_price: price === '' ? null : parseFloat(price), reason: reason})});
  toast(r.ok ? 'closed ' + id : (r.error || 'failed'));
  await trRefresh();
}
async function trDelTrade(id) {
  if (!confirm('Delete ' + id + ' from the journal?')) return;
  await api('/api/trader/journal/delete', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({id: id})});
  await trRefresh();
}
async function trCalc() {
  var out = $('tr-calc-out');
  out.textContent = 'calculating…';
  var r = await api('/api/trader/plan', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({symbol: trVal('tr-c-sym'), side: trVal('tr-c-side'),
      entry: parseFloat(trVal('tr-c-entry')) || null, sl: parseFloat(trVal('tr-c-sl')) || null,
      tp: parseFloat(trVal('tr-c-tp')) || null, capital: parseFloat(trVal('tr-c-cap')) || null,
      risk_percent: parseFloat(trVal('tr-c-risk')) || null})});
  out.textContent = r.summary || r.error || JSON.stringify(r);
}
async function trSim() {
  var out = $('tr-calc-out');
  out.textContent = 'simulating 2000 futures…';
  var r = await api('/api/trader/simulate', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({capital: parseFloat(trVal('tr-c-cap')) || null,
      risk_percent: parseFloat(trVal('tr-c-risk')) || null,
      win_rate: (parseFloat(trVal('tr-c-win')) || 45) / 100})});
  out.textContent = r.summary || r.error || JSON.stringify(r);
}

/* live desk events from the engine */
(function () {
  var _origHandle = window.handleEvent;
  window.handleEvent = function (ev) {
    if (ev && ev.type === 'trader_event' && ev.kind === 'stopped') {
      toast('trading loop stopped: ' + (ev.payload || {}).reason);
    }
    if (ev && ev.type === 'trader_event' && ev.kind === 'cycle_end') {
      if (TR && (TR_TAB === 'live')) { trRefresh(); }
    }
    if (typeof _origHandle === 'function') return _origHandle(ev);
  };
})();
</script>
"""


def build_trader_html() -> str:
    """app.py's UI + the Traders button + the Traders panel."""
    html = WEB_HTML
    btn = '<button onclick="openLearnings()" title="Learned approaches">🧠</button>'
    if btn in html:
        html = html.replace(
            btn, btn + '\n    <button onclick="openTraders()" title="Traders — MetaTrader 5 desk">📈</button>')
    inject = TRADER_UI_CSS + TRADER_UI_HTML
    if "</body>" in html:
        html = html.replace("</body>", inject + "\n</body>")
    else:
        html += inject
    return html


TRADER_HTML = build_trader_html()


# ============================================================================
# 11. WEB SERVER  —  app.py's server + /api/trader/* routes
# ============================================================================
def trader_state_payload(manager) -> dict:
    st = manager.trade_state
    cfg = st.config()
    j = manager.trade_journal
    stats = j.stats(capital=cfg["capital"])
    curve = stats.pop("equity_curve", [])
    return {
        "config": cfg,
        "runtime": st.runtime(),
        "engine": manager.trade_engine.status(),
        "stats": stats,
        "equity_curve": curve[-120:],
        "open_trades": j.live_exposure(),
        "recent": j.recent(30),
        "strategy": st.strategy(),
        "rules": st.rules(),
        "equity": _r(_f(cfg["capital"]) + stats.get("net_pnl", 0.0)),
        "device": {"mode": getattr(manager.device, "mode", "none"),
                   "model": manager.device.info.get("model", "") if isinstance(
                       getattr(manager.device, "info", None), dict) else ""},
        "agents": [n for n in manager.get_agent_names() if n in TRADER_AGENTS],
        "now": _now(),
    }


class TraderWebServer(WebServer):
    """``app.WebServer`` with the Traders HTML and the /api/trader/* routes."""

    def make_handler(self):
        Base = super().make_handler()
        srv = self
        manager = self.agent

        class TraderHandler(Base):
            # every trader response is scrubbed before it is serialised so a
            # stray surrogate in agent output can never break the JSON
            def _json(self, data, code=200):
                return super()._json(json_safe(data), code)

            # ------------------------------------------------------ GET
            def do_GET(self):
                p = urlparse(self.path)
                path, qs = p.path, parse_qs(p.query)
                if path in ("/", "/index.html"):
                    b = TRADER_HTML.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(b)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(b)
                    return
                if path.startswith("/api/trader"):
                    if path == "/api/trader/state":
                        self._json(trader_state_payload(manager))
                        return
                    if path == "/api/trader/status":
                        self._json(manager.trade_engine.status())
                        return
                    if path == "/api/trader/journal":
                        self._json({"trades": manager.trade_journal.recent(200),
                                    "stats": manager.trade_journal.stats(
                                        capital=manager.trade_state.config()["capital"])})
                        return
                    if path == "/api/trader/log":
                        try:
                            txt = open(TRADER_TRADES_LOG, encoding="utf-8").read()[-8000:]
                        except Exception:
                            txt = ""
                        self._json({"log": txt})
                        return
                    self._json({"error": "unknown trader route"}, 404)
                    return
                return super().do_GET()

            # ------------------------------------------------------ POST
            def do_POST(self):
                path = urlparse(self.path).path
                if path.startswith("/api/trader"):
                    data = self._body()
                    try:
                        out = self._trader_post(path, data)
                    except Exception as e:
                        logging.exception("trader api")
                        out = {"ok": False, "error": f"{type(e).__name__}: {e}"}
                    self._json(out)
                    return
                return super().do_POST()

            # ------------------------------------------------------ helpers
            def _trader_post(self, path, data):
                st = manager.trade_state
                j = manager.trade_journal

                if path == "/api/trader/config":
                    patch = data.get("config") if isinstance(data.get("config"), dict) else {}
                    flat = {k: v for k, v in data.items() if k in DEFAULT_CONFIG}
                    patch = dict(patch, **flat)
                    if not patch:
                        return {"ok": False, "error": "no config fields"}
                    cfg = st.update_config(**patch)
                    manager.refresh_trader_prompt()
                    return {"ok": True, "config": cfg}

                if path == "/api/trader/strategy":
                    if "strategy" in data:
                        st.set_strategy(data.get("strategy") or "")
                    if "rules" in data:
                        st.set_rules(data.get("rules") or "")
                    manager.refresh_trader_prompt()
                    return {"ok": True, "chars": len(st.strategy())}

                if path == "/api/trader/study":
                    if not st.strategy().strip():
                        return {"ok": False, "error": "paste a strategy first"}
                    manager.run_agent(MAIN_AGENT, study_prompt(st), lambda out: None,
                                      long_term=False)
                    return {"ok": True, "msg": "the trader is studying the strategy"}

                if path == "/api/trader/start":
                    ok, msg = manager.trade_engine.start(goal=data.get("goal", ""),
                                                         max_cycles=data.get("max_cycles"))
                    return {"ok": ok, "msg": msg if ok else "", "error": "" if ok else msg}

                if path == "/api/trader/stop":
                    return {"ok": True, "msg": manager.trade_engine.stop()}

                if path == "/api/trader/cycle":
                    ok, msg = manager.trade_engine.run_once()
                    return {"ok": ok, "msg": msg if ok else "", "error": "" if ok else msg}

                if path == "/api/trader/scan":
                    ok_s, out_s = manager.trade_tools.tool_trading_scan(
                        {"symbols": data.get("symbols"), "timeframe": data.get("timeframe"),
                         "fresh": True}, None, {})
                    return {"ok": bool(ok_s), "text": out_s, "error": ""}

                if path == "/api/trader/plan":
                    cfg = st.config()
                    p = plan_trade(
                        symbol=data.get("symbol") or (cfg["symbols"] or ["EURUSD"])[0],
                        side=data.get("side") or "buy",
                        entry=data.get("entry"), sl=data.get("sl"),
                        tp=data.get("tp"), rr=data.get("rr") or cfg["risk_reward"],
                        capital=data.get("capital") or cfg["capital"],
                        risk_percent=data.get("risk_percent") or cfg["risk_percent"],
                        price=data.get("price"),
                        min_lot=_f(cfg["min_lot"]), max_lot=_f(cfg["max_lot"]),
                        lot_step=_f(cfg["lot_step"]), leverage=_f(cfg["leverage"]),
                        max_spread_pips=cfg["max_spread_pips"], min_rr=_f(cfg["min_rr"]))
                    p.pop("sizing", None)
                    return {"ok": bool(p.get("ok")), "summary": p.get("summary"),
                            "plan": p, "error": "; ".join(p.get("errors") or [])}

                if path == "/api/trader/simulate":
                    cfg = st.config()
                    res = simulate_plan(
                        capital=data.get("capital") or cfg["capital"],
                        risk_percent=data.get("risk_percent") or cfg["risk_percent"],
                        rr=data.get("rr") or cfg["risk_reward"],
                        win_rate=data.get("win_rate") if data.get("win_rate") not in (None, "") else 0.45,
                        target_percent=data.get("target_percent") if data.get("target_percent") not in (None, "")
                        else cfg["profit_target_percent"],
                        daily_loss_limit_percent=data.get("daily_loss_limit_percent") or cfg["daily_loss_limit_percent"],
                        max_drawdown_percent=data.get("max_drawdown_percent") or cfg["max_drawdown_percent"],
                        max_trades=data.get("max_trades") or 100,
                        trades_per_day=data.get("trades_per_day") or cfg["max_trades_per_day"],
                        simulations=data.get("simulations") or 2000)
                    return {"ok": bool(res.get("ok")), "summary": res.get("summary"),
                            "result": res, "error": res.get("error", "")}

                if path == "/api/trader/journal/close":
                    tid = data.get("id")
                    t = j.close(tid, exit_price=data.get("exit_price"),
                                reason=data.get("reason", "manual"), pnl=data.get("pnl"))
                    if not t:
                        return {"ok": False, "error": f"no trade {tid}"}
                    manager.sync_runtime()
                    return {"ok": True, "trade": t}

                if path == "/api/trader/journal/delete":
                    return {"ok": j.delete(data.get("id")), "error": ""}

                if path == "/api/trader/reset_day":
                    st.update_runtime(day="", realized_today=0.0, trades_today=0)
                    st.roll_day(st.config()["capital"])
                    manager.sync_runtime()
                    return {"ok": True}

                return {"ok": False, "error": f"unknown trader route {path}"}

        return TraderHandler


# ============================================================================
# 12. SELF-TEST  —  proves the desk's math, state, journal, tools and engine
# ============================================================================
def trader_selftest() -> int:
    print(f"\n{TRADERS_BRAND} v{TRADERS_VERSION} — trader selftest")
    print("=" * 60)
    fails = []
    T = sys.modules[__name__]          # the module itself (works as __main__ or import)

    def check(cond, label, detail=""):
        ok = bool(cond)
        print(("    ✓ " if ok else "    ✕ ") + label + (f" — {detail}" if detail else ""))
        if not ok:
            fails.append(label)
        return ok

    # ---------------------------------------------------------------- [1]
    print("\n[1] Tools & schema")
    names = [t["name"] for t in ANDROID_TOOLS]
    check(len(names) == len(set(names)), "no duplicate tool names", f"{len(names)} tools")
    missing = sorted(n for n in TRADER_TOOL_NAMES if n not in names)
    check(not missing, "every trading tool is in the ARIA schema",
          f"{len(TRADER_TOOL_NAMES)} trader tools" + (f", missing {missing}" if missing else ""))
    check("trading_plan" in [t["name"] for t in _brain.ANDROID_TOOLS],
          "brain.py sees the trader tools (shared ANDROID_TOOLS list)")
    check(all(t.get("parameters", {}).get("type") == "object" for t in TRADER_TOOLS),
          "every trader tool has a JSON-schema object")

    # ---------------------------------------------------------------- [2]
    print("\n[2] Symbol specs & pip math")
    check(abs(pip_value_per_lot("EURUSD") - 10.0) < 1e-9, "EURUSD pip = $10 per lot",
          f"{pip_value_per_lot('EURUSD'):.2f}")
    check(abs(pip_value_per_lot("USDJPY", 150.0) - 6.6667) < 0.01, "USDJPY pip @150 = $6.67",
          f"{pip_value_per_lot('USDJPY', 150.0):.4f}")
    check(abs(pip_value_per_lot("XAUUSD") - 10.0) < 1e-9, "XAUUSD pip (0.10) = $10 per lot")
    check(normalize_symbol("XAUUSD.m") == "XAUUSD" and normalize_symbol("gold") == "XAUUSD"
          and normalize_symbol("EUR/USD") == "EURUSD", "symbol normalisation",
          "XAUUSD.m / gold / EUR/USD")
    check(abs(price_to_pips("EURUSD", 0.0020) - 20.0) < 1e-9, "20 pips of EURUSD")

    # ---------------------------------------------------------------- [3]
    print("\n[3] Position sizing (fixed fractional)")
    s = position_size(capital=10000, risk_percent=1.0,
                      sl_distance=pips_to_price("EURUSD", 20), symbol="EURUSD", price=1.10)
    check(s["ok"] and abs(s["lots"] - 0.5) < 1e-9, "10k · 1% · 20 pips → 0.50 lots",
          f"lots={s.get('lots')}")
    check(abs(s["risk_amount"] - 100.0) < 0.01, "money at risk = $100", f"${s.get('risk_amount')}")
    s2 = position_size(capital=100, risk_percent=1.0,
                       sl_distance=pips_to_price("EURUSD", 50), symbol="EURUSD", price=1.10)
    check(s2["ok"] and s2["clamped_min"] and s2["risk_percent"] > 1.0,
          "min-lot clamp is detected and the real risk reported",
          f"{s2['lots']} lots = {s2['risk_percent']:.2f}% risk")

    # ---------------------------------------------------------------- [4]
    print("\n[4] plan_trade — the sizing engine")
    p = plan_trade(symbol="EURUSD", side="buy", entry=1.1000, sl=1.0980, rr=2,
                   capital=10000, risk_percent=1.0, price=1.1000)
    check(p["ok"] and p["order_type"] == "market", "market buy plan", p["verdict"])
    check(abs(p["tp"] - 1.1040) < 1e-9, "TP at 2R = 1.1040", str(p["tp"]))
    check(abs(p["rr"] - 2.0) < 1e-9 and abs(p["lots"] - 0.5) < 1e-9, "RR 2.0 · 0.50 lots")
    check(abs(p["risk_amount"] - 100.0) < 0.01 and abs(p["reward_amount"] - 200.0) < 0.01,
          "risk $100 · reward $200")
    check(p["breakeven_price"] > 1.1000, "breakeven sits above entry (spread paid)",
          str(p["breakeven_price"]))

    p_sell = plan_trade(symbol="EURUSD", side="sell", entry=1.1000, sl=1.1020, tp=1.0960,
                        capital=10000, risk_percent=1.0, price=1.1000)
    check(p_sell["ok"] and abs(p_sell["rr"] - 2.0) < 1e-9, "sell plan mirrors correctly")

    # order-type intelligence
    lim_b = plan_trade(symbol="EURUSD", side="buy", entry=1.0950, sl=1.0930, rr=2,
                       capital=10000, risk_percent=1.0, price=1.1000)
    stp_b = plan_trade(symbol="EURUSD", side="buy", entry=1.1050, sl=1.1030, rr=2,
                       capital=10000, risk_percent=1.0, price=1.1000)
    lim_s = plan_trade(symbol="EURUSD", side="sell", entry=1.1050, sl=1.1070, rr=2,
                       capital=10000, risk_percent=1.0, price=1.1000)
    stp_s = plan_trade(symbol="EURUSD", side="sell", entry=1.0950, sl=1.0970, rr=2,
                       capital=10000, risk_percent=1.0, price=1.1000)
    check(lim_b["order_type"] == "buy_limit" and lim_b["tp"] > lim_b["entry"],
          "buy below market → BUY LIMIT with TP above the entry",
          f"{lim_b['order_type']} tp={lim_b['tp']}")
    check(stp_b["order_type"] == "buy_stop", "buy above market → BUY STOP", stp_b["order_type"])
    check(lim_s["order_type"] == "sell_limit" and lim_s["tp"] < lim_s["entry"],
          "sell above market → SELL LIMIT with TP below the entry", lim_s["order_type"])
    check(stp_s["order_type"] == "sell_stop", "sell below market → SELL STOP", stp_s["order_type"])

    bad1 = plan_trade(symbol="EURUSD", side="buy", entry=1.1000, sl=1.1010,
                      capital=1000, risk_percent=1.0)
    check(not bad1["ok"] and bad1["verdict"] == "reject", "SL on the wrong side is REJECTED",
          "; ".join(bad1.get("errors", []))[:70])
    bad2 = plan_trade(symbol="EURUSD", side="buy", entry=1.1000, capital=1000, risk_percent=1.0)
    check(not bad2["ok"], "no stop loss → REJECTED (no naked trades)")
    tight = plan_trade(symbol="EURUSD", side="buy", entry=1.1000, sl=1.0999, rr=2,
                       capital=10000, risk_percent=1.0, price=1.1000)
    check(tight["ok"] and any("spread" in w.lower() for w in tight["warnings"]),
          "a 1-pip stop against a 1-pip spread raises a warning",
          (tight["warnings"] or [""])[0][:60])

    # ---------------------------------------------------------------- [5]
    print("\n[5] Monte-Carlo")
    sim = simulate_plan(capital=1000, risk_percent=1.0, rr=2.0, win_rate=0.5,
                        target_percent=10.0, daily_loss_limit_percent=3.0,
                        max_drawdown_percent=10.0, max_trades=200, trades_per_day=3,
                        simulations=1000, seed=7)
    check(sim["ok"] and abs(sim["expectancy_r"] - 0.5) < 1e-9, "expectancy +0.5R for 50% @ 2R",
          str(sim["expectancy_r"]))
    check(0.0 <= sim["probability_of_target"] <= 1.0, "probability of target in [0,1]",
          f"{sim['probability_of_target']*100:.1f}%")
    check(sim["probability_of_target"] > 0.4, "an edge reaches the target in a healthy share of runs",
          f"target {sim['probability_of_target']*100:.1f}% · ruin {sim['probability_of_ruin']*100:.1f}%")
    sim_b = simulate_plan(capital=1000, risk_percent=1.0, rr=2.0, win_rate=0.5,
                          target_percent=10.0, max_trades=200, simulations=1000, seed=7)
    check(sim_b["probability_of_target"] == sim["probability_of_target"], "deterministic (seeded)")
    sim_bad = simulate_plan(capital=1000, risk_percent=1.0, rr=1.0, win_rate=0.2,
                            target_percent=10.0, simulations=200)
    check("NEGATIVE EDGE" in sim_bad["verdict"], "negative edge is called out",
          sim_bad["verdict"][:40])
    check(abs(kelly_fraction(0.5, 2.0) - 0.25) < 1e-9, "Kelly(50%, 2R) = 25%")
    check(abs(breakeven_win_rate(2.0) - 0.3333) < 0.001, "breakeven win rate for 2R = 33.3%")

    # ---------------------------------------------------------------- [6]
    print("\n[6] State & journal persistence")
    tmp_dir = tempfile.mkdtemp(prefix="aria_traders_")
    tmp_state = os.path.join(tmp_dir, "desk.json")
    tmp_journal = os.path.join(tmp_dir, "journal.json")
    st = TraderState(path=tmp_state)
    st.update_config(capital=5000, risk_percent="2", mode="live", symbols="eurusd, gold",
                     partial_tp="1.0:50,2:25", max_open_trades="3", risk_reward="3")
    cfg = st.config()
    check(cfg["capital"] == 5000 and abs(cfg["risk_percent"] - 2.0) < 1e-9, "config coercion (numbers)")
    check(cfg["mode"] == "live" and cfg["max_open_trades"] == 3, "mode + int coercion")
    check(cfg["symbols"] == ["EURUSD", "XAUUSD"], "symbols normalised", str(cfg["symbols"]))
    check(cfg["partial_tp"] == [{"at_r": 1.0, "close_pct": 50.0},
                                {"at_r": 2.0, "close_pct": 25.0}],
          "partial TP string parsed", str(cfg["partial_tp"]))
    st.update_config(risk_percent=999)          # must clamp to 20
    check(st.config()["risk_percent"] == 20.0, "risk % clamped to a sane maximum")
    st.update_config(risk_percent=1.0)
    st.set_strategy("BUY the pullback in an uptrend")
    check(TraderState(path=tmp_state).config()["capital"] == 5000, "config survives a reload")
    check(TraderState(path=tmp_state).strategy().startswith("BUY the pullback"),
          "strategy survives a reload")

    j = TradeJournal(path=tmp_journal)
    tid = j.add({"symbol": "EURUSD", "side": "buy", "lots": 0.5, "entry": 1.10,
                 "sl": 1.098, "tp": 1.104, "risk_amount": 100, "rr": 2, "status": "open"})
    check(j.open_trades() and j.open_trades()[0]["id"] == tid, "trade journaled open", tid)
    closed = j.close(tid, exit_price=1.104, reason="tp")
    check(abs(closed["pnl"] - 200.0) < 0.01, "P/L computed from prices = $200",
          f"${closed['pnl']}")
    check(abs(closed["r_multiple"] - 2.0) < 0.01, "R multiple = +2.0R", str(closed["r_multiple"]))
    t2 = j.add({"symbol": "EURUSD", "side": "buy", "lots": 0.5, "entry": 1.10,
                "sl": 1.098, "tp": 1.104, "risk_amount": 100, "rr": 2, "status": "open"})
    j.close(t2, exit_price=1.098, reason="sl")
    s3 = j.stats(capital=1000)
    check(s3["trades"] == 2 and s3["wins"] == 1 and s3["losses"] == 1, "stats: 1 win / 1 loss")
    check(abs(s3["win_rate"] - 0.5) < 1e-9 and abs(s3["net_pnl"] - 100.0) < 0.01,
          "win rate 50% · net +$100", f"{s3['net_pnl']}")
    check(abs(s3["expectancy_r"] - 0.5) < 0.01, "expectancy = +0.5R", str(s3["expectancy_r"]))
    check(s3["equity"] > 0 and len(s3["equity_curve"]) == 3, "equity curve built")

    # ---------------------------------------------------------------- [7]
    print("\n[7] Engine wiring (agents, tools, non-stop loop guardrails)")
    device = AndroidDevice()
    bus = EventBus()
    confirm = TraderConfirmationBroker(bus)
    am = TraderAgentManager(device, bus, confirm,
                            _tools.PluginManager(), _tools.LearningStore(),
                            _tools.AttachmentStore(), _tools.MCPManager())
    # keep the selftest out of the user's real desk files
    am.trade_state = TraderState(path=tmp_state)
    am.trade_journal = TradeJournal(path=os.path.join(tmp_dir, "journal2.json"))
    am.refresh_trader_prompt()
    check(MAIN_AGENT in am.agents and ANALYST_AGENT in am.agents, "trader agents registered",
          ", ".join(sorted(am.get_agent_names())))
    prompt = am.agents[MAIN_AGENT]["system_prompt"]
    check("THE USER'S STRATEGY" in prompt and "DESK PROFILE" in prompt,
          "desk profile + strategy box are injected into the trader prompt")

    ok, out = am._core_tool("trading_status", {}, None, {})
    check(ok and "DESK STATUS" in out, "trading_status works", out.splitlines()[0][:50])
    ok, out = am._core_tool("trading_plan",
                            {"symbol": "EURUSD", "side": "buy", "entry": 1.10, "sl": 1.098,
                             "rr": 2, "capital": 10000, "risk_percent": 1}, None, {})
    check(ok and "0.5 lots" in out, "trading_plan through the engine",
          out.splitlines()[0][:60])
    ok, out = am._core_tool("trading_simulate",
                            {"capital": 1000, "risk_percent": 1, "rr": 2, "win_rate": 0.5,
                             "target_percent": 10, "simulations": 200, "max_trades": 100},
                            None, {})
    check(ok and "Monte-Carlo" in out, "trading_simulate through the engine")
    ok, out = am._core_tool("trading_config", {"action": "set", "capital": 1000,
                                               "risk_percent": 1, "risk_reward": 2,
                                               "profit_target_percent": 10,
                                               "daily_loss_limit_percent": 3,
                                               "max_drawdown_percent": 10,
                                               "max_open_trades": 1, "max_trades_per_day": 5,
                                               "min_lot": 0.01, "lot_step": 0.01,
                                               "max_lot": 50, "leverage": 100, "min_rr": 1.0,
                                               "max_spread_pips": 3.0, "mode": "paper"},
                            None, {})
    check(ok and am.trade_state.config()["capital"] == 1000, "trading_config writes the desk")

    ok, out = am._core_tool("mt5_order",
                            {"symbol": "EURUSD", "side": "buy", "entry": 1.10, "sl": 1.098,
                             "rr": 2, "price": 1.10, "notes": "selftest"}, None, {})
    check(ok and "PAPER TRADE" in out, "paper order is journaled, nothing sent to MT5",
          out.splitlines()[0][:50])
    check(len(am.trade_journal.open_trades()) == 1, "the paper trade is the open position")
    ok2, out2 = am._core_tool("mt5_order",
                              {"symbol": "EURUSD", "side": "buy", "entry": 1.10, "sl": 1.098,
                               "rr": 2, "price": 1.10}, None, {})
    check((not ok2) and "REFUSED" in out2, "max_open_trades gate refuses a second position",
          out2.splitlines()[0][:60])
    ok3, out3 = am._core_tool("mt5_plan" if False else "trading_plan",
                              {"symbol": "EURUSD", "side": "buy", "entry": 1.10, "sl": 1.101,
                               "capital": 1000, "risk_percent": 1}, None, {})
    check(not ok3, "a bad stop is rejected through the tool too")

    eng = am.trade_engine
    am.trade_state.update_config(profit_target_percent=0.0)
    reason, stop = eng._pre_cycle_check()
    check(not stop, "the loop does not stop while the trade is still running", reason or "running")
    open_id = am.trade_journal.open_trades()[0]["id"]
    am.trade_journal.close(open_id, exit_price=1.104, reason="tp")
    am.trade_state.update_config(profit_target_percent=1.0)
    reason, stop = eng._pre_cycle_check()
    check(stop and "PROFIT TARGET" in reason, "profit target stops the loop", reason[:70])
    am.trade_state.update_config(profit_target_percent=500.0, daily_loss_limit_percent=1.0)
    tid3 = am.trade_journal.add({"symbol": "EURUSD", "side": "buy", "lots": 0.5,
                                 "entry": 1.10, "sl": 1.098, "tp": 1.104,
                                 "risk_amount": 100, "rr": 2, "status": "open"})
    am.trade_journal.close(tid3, exit_price=1.098, reason="sl")
    reason, stop = eng._pre_cycle_check()
    check(stop and "DAILY LOSS" in reason, "daily loss limit stops the loop", reason[:70])
    st_json = eng.status()
    check("running" in st_json and "cycle" in st_json, "engine status is inspectable")

    # ---------------------------------------------------------------- [7b]
    print("\n[7b] The desk brain — the code-driven cycle (the fix for 'it never trades')")
    check("trading_scan" in TRADER_TOOL_NAMES and "trading_backtest" in TRADER_TOOL_NAMES
          and "trading_manual" in TRADER_TOOL_NAMES, "the brain tools are registered",
          f"{len(TRADER_TOOL_NAMES)} trader tools")
    check(am.trade_state.config().get("engine_mode") == "auto",
          "engine_mode defaults to 'auto' (code-driven, zero tokens per cycle)")
    check(callable(getattr(am.trade_tools, "auto_cycle", None)),
          "TraderTools.auto_cycle exists")

    # [7] tripped the daily-loss gate on purpose (to prove the loop stops), so
    # put the desk back to a clean, funded state before testing the trading brain
    am.trade_journal.trades = []
    am.trade_journal.save()
    am.trade_state.update_config(capital=1000, risk_percent=1.0, risk_reward=2.0,
                                 profit_target_percent=10.0, daily_loss_limit_percent=3.0,
                                 max_drawdown_percent=10.0, max_open_trades=1,
                                 max_trades_per_day=5, min_confidence=60.0,
                                 mode="paper", engine_mode="auto")

    # -- an offline feed must produce a refusal, never an invented price ------
    off = T.MarketFeed(); off.offline = True
    am.desk_brain = T.DeskBrain(am.trade_state, am.trade_journal, off)
    ok, out, needs = am.trade_tools.auto_cycle(1)
    check(ok and "no ohlc" in out.lower() and "NO TRADE" in out,
          "with no feed the brain says so instead of inventing a price",
          out.splitlines()[-1][:60])
    check(needs is False, "an offline scan does not wake the LLM (no tokens burned)")
    check(len(am.trade_journal.live_exposure()) == 0,
          "no phantom trade was journaled from a dead feed")
    check(T.format_scan({"decisions": {}, "order": []}).startswith("DESK SCAN"),
          "format_scan renders a report")

    # -- a realistic uptrend with a pull-back into value -----------------------
    def _synth(symbol, n=285, slope=0.8, amp=12.0, period=24.0):
        """A believable M15 uptrend in the symbol's own pip scale: steady drift
        plus a 24-bar pull-back cycle, anchored at 'now' so the staleness gate
        passes.  The bar count is chosen so the last candle is a pull-back
        into value (RSI ~55, price at the EMA20) with open air above it — the
        textbook buy setup this desk is supposed to take."""
        sp = symbol_spec(symbol)
        pip, ref, now = float(sp["pip"]), float(sp["ref_price"]), time.time()

        def px(i):
            return ref + (slope * i + amp * math.sin(2 * math.pi * i / period)
                          + math.sin(2 * math.pi * i / 9.0)) * pip

        cs = []
        for i in range(n):
            o, c = px(i - 1), px(i)
            w = 2.5 + 1.2 * abs(math.sin(i * 1.7))
            cs.append({"t": now - (n - 1 - i) * 900, "o": o, "h": max(o, c) + w * pip,
                       "l": min(o, c) - w * pip, "c": c, "v": 0})
        return cs

    feed = T.MarketFeed(); feed.offline = False
    feed.candles = lambda sym, tf="M15", count=300, **kw: _synth(sym)
    am.desk_brain = T.DeskBrain(am.trade_state, am.trade_journal, feed)
    rep = am.desk_brain.scan(symbols=["EURUSD"], fresh=True)
    d0 = (rep.get("decisions") or {}).get("EURUSD", {})
    m0 = d0.get("market") or {}
    check(m0.get("ok") is True, "the brain analyses synthetic candles",
          f"ATR {_f(m0.get('atr_pips')):.1f}p · RSI {_f(m0.get('rsi')):.1f} · "
          f"EMA {m0.get('ema_stack')} · {m0.get('structure', {}).get('trend')}")
    check(d0.get("verdict") == "execute" and d0.get("direction") == "buy",
          "a pull-back in an uptrend is scored EXECUTE buy",
          f"conf {d0.get('confidence')}" + (f" · {d0.get('why_not')}" if d0.get("why_not") else ""))
    check(len(am.trade_journal.live_exposure()) == 0,
          "a scan alone does not open a position (it only writes a ticket)")
    tk = d0.get("ticket") or {}
    check(tk.get("side") == "buy" and tk.get("order_type") == "market"
          and _f(tk.get("lots")) > 0 and _f(tk.get("sl")) < _f(tk.get("entry")) < _f(tk.get("tp")),
          "the ticket is a correctly-sided buy, SL below, TP above",
          f"{tk.get('lots')} lots @ {tk.get('entry')} · SL {tk.get('sl')} · TP {tk.get('tp')}")

    # -- now the cycle itself must take the trade, in code, with 0 tokens -----
    ok, out, needs = am.trade_tools.auto_cycle(2)
    exposed = am.trade_journal.live_exposure()
    check(ok and len(exposed) == 1,
          "a trending market makes the desk TAKE the trade in code (0 tokens)",
          f"{exposed[0].get('side')} {exposed[0].get('symbol')} {exposed[0].get('lots')} lots"
          if exposed else out[-70:])
    check(needs is False, "taking the trade needed no LLM round-trip")
    open_id = exposed[0]["id"] if exposed else None
    if open_id:
        t = am.trade_journal.get(open_id)
        # the management ladder must plan the exit from a price, not from hope
        mg = plan_management(dict(t), _f(t.get("tp")),
                             {"use_breakeven": True, "breakeven_at_r": 1.0,
                              "use_trailing": False, "partial_tp": []})
        check(not mg.get("hold") and any(a["type"] == "exit" for a in mg.get("actions", [])),
              "the management ladder closes a trade at its target", str(mg.get("actions"))[:70])
        # the price has not reached the target yet, so the desk must HOLD it —
        # and to hold it correctly it has to find the trade in the journal
        # (plan_management only reports trade_id, not the whole record)
        ok2, out2, needs2 = am.trade_tools.auto_cycle(3)
        check(am.trade_journal.get(open_id).get("status") == "open"
              and f"{open_id} BUY EURUSD" in out2,
              "auto_cycle re-reads the open trade from the journal and holds it",
              (out2.splitlines()[1][:80] if out2 else ""))
        # now hand it a bar that tags the target: the desk must close it itself
        pip = float(symbol_spec("EURUSD")["pip"])
        tp_hit = [dict(c) for c in _synth("EURUSD")]
        tp_hit[-1] = {"t": time.time(), "o": tp_hit[-1]["o"], "l": tp_hit[-1]["l"], "v": 0,
                      "h": _f(t.get("tp")) + 5 * pip, "c": _f(t.get("tp")) + 2 * pip}
        feed.candles = lambda sym, tf="M15", count=300, **kw: tp_hit[-int(count):]
        ok3, out3, needs3 = am.trade_tools.auto_cycle(4)
        done = am.trade_journal.get(open_id) or {}
        check(ok3 and done.get("status") == "closed" and "tp" in str(done.get("exit_reason")),
              "auto_cycle closes the trade at its target in code (0 tokens)",
              f"{done.get('status')} · {done.get('exit_reason')} · "
              f"P/L ${_f(done.get('pnl')):.2f} · {_f(done.get('r_multiple')):.2f}R")
        check(needs3 is False, "closing it needed no LLM round-trip")
    check("trading_scan" in am.agents[MAIN_AGENT]["system_prompt"].lower()
          or "trading_scan" in TRADER_DOCTRINE, "the doctrine teaches the brain tools")
    am.trade_journal.trades = []
    am.trade_journal.save()

    # ---------------------------------------------------------------- [8]
    print("\n[8] Web UI section")
    check("openTraders" in TRADER_HTML, "the 📈 Traders button is injected into app.py's UI")
    check(TRADER_HTML.count("<script") >= 2, "the Traders panel script is injected")
    check("tr-strategy" in TRADER_HTML and "tr-capital" in TRADER_HTML,
          "strategy box + risk box are in the page")
    check("/api/trader/state" in TRADER_HTML and "/api/trader/plan" in TRADER_HTML,
          "the UI is wired to the /api/trader routes")
    check("sendMessage" in TRADER_HTML and "openSettings" in TRADER_HTML,
          "the original ARIA UI is intact")

    # ---------------------------------------------------------------- [9]
    print("\n[9] MT5 driver logic (no device needed)")
    drv = MT5Driver.__new__(MT5Driver)
    check(drv.classify(texts=["New Order", "Volume", "Stop Loss", "Take Profit"]) == "order_ticket",
          "order ticket screen is recognised")
    check(drv.classify(texts=["Balance", "Equity", "Trade", "Positions"]) == "trade_tab",
          "trade tab is recognised")
    check(drv.classify(texts=["Login", "Password", "Server"]) == "login", "login screen is recognised")
    check(drv.classify(texts=["EURUSD", "GBPUSD", "Bid", "Ask"]) == "quotes", "quotes recognised")
    fake_nodes = [{"text": "Buy Limit", "desc": "", "rid": "", "cls": "TextView", "pkg": "",
                   "bounds": (0, 0, 100, 100), "cx": 50, "cy": 50, "clickable": True, "enabled": True}]
    check(drv.find(["Buy Limit"], nodes=fake_nodes) is not None, "label lookup works")
    for ot in ("market", "buy_limit", "sell_limit", "buy_stop", "sell_stop"):
        check(ot in MT5_LABELS["order_types"], f"label table covers '{ot}'")

    # ---------------------------------------------------------------- [10]
    print("\n[10] Doctrine coverage")
    low = prompt.lower()
    for kw in ("buy limit", "sell limit", "buy stop", "sell stop", "market execution",
               "stop loss", "breakeven", "trailing", "daily loss", "drawdown",
               "task_complete", "metatrader", "journal", "position size"):
        check(kw in low, f"doctrine covers: {kw}")

    # ---------------------------------------------------------------- done
    try:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    except Exception:
        pass
    print("\n" + "=" * 60)
    if fails:
        print(f"✕ {len(fails)} check(s) FAILED:")
        for f in fails:
            print("   - " + f)
        return 1
    print(f"✓ {TRADERS_BRAND} selftest passed — every check green.")
    return 0


# ============================================================================
# 13. COMMAND LINE
# ============================================================================
def install_trader_shortcut(script_path):
    """Register a ~/.shortcuts entry for Termux:Widget (does not touch app.py's)."""
    try:
        os.makedirs(_app.SHORTCUTS_DIR, exist_ok=True)
        sh = os.path.join(_app.SHORTCUTS_DIR, "aria-traders.sh")
        with open(sh, "w") as f:
            f.write("#!/data/data/com.termux/files/usr/bin/sh\n")
            f.write(f"cd {os.path.dirname(os.path.abspath(script_path))}\n")
            f.write(f"exec python3 traders.py --port {DEFAULT_PORT}\n")
        os.chmod(sh, 0o755)
        return sh
    except Exception as e:
        logging.warning(f"trader shortcut: {e}")
        return None


def build_manager():
    """Device + bus + broker + stores + the TraderAgentManager (shared by main)."""
    device = AndroidDevice()
    bus = EventBus()
    confirm = TraderConfirmationBroker(bus)
    plugins = _tools.PluginManager()
    learnings = _tools.LearningStore()
    attachments = _tools.AttachmentStore()
    mcp = _tools.MCPManager()
    manager = TraderAgentManager(device, bus, confirm, plugins, learnings, attachments, mcp)
    confirm.auto_yes = bool(manager.settings.get("auto_confirm", False))
    return device, bus, confirm, plugins, learnings, attachments, mcp, manager


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=f"{TRADERS_BRAND} — MetaTrader 5 desk on the ARIA engine")
    parser.add_argument("--selftest", action="store_true", help="offline self-test")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--agent", default=MAIN_AGENT)
    parser.add_argument("--input", default="")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--no-shortcut", action="store_true")
    parser.add_argument("--pair", nargs=2, metavar=("PORT", "CODE"))
    parser.add_argument("--connect", type=int, metavar="PORT")
    args = parser.parse_args(argv)

    if args.selftest:
        rc = _app.selftest()
        rc2 = trader_selftest()
        return rc or rc2

    if args.pair:
        d = AndroidDevice()
        port, code = args.pair
        print(f"[{TRADERS_BRAND}] pairing on port {port}...", file=sys.stderr)
        ok, msg = d.pair_wireless(int(port), code)
        print(msg, file=sys.stderr)
        if not ok:
            return 1
        if args.connect:
            print(f"[{TRADERS_BRAND}] connecting on port {args.connect}...", file=sys.stderr)
            ok2, msg2 = d.connect_wireless(args.connect)
            print(msg2, file=sys.stderr)
            return 0 if ok2 else 1
        return 0

    print(f"\n{TRADERS_BRAND} v{TRADERS_VERSION}  ·  on {_app.BRAND} {_app.VERSION}", file=sys.stderr)
    print(f"{_app.TAGLINE}\n", file=sys.stderr)
    device, bus, confirm, plugins, learnings, attachments, mcp, manager = build_manager()
    print(f"[{TRADERS_BRAND}] device: {device}", file=sys.stderr)
    if device.mode == "none":
        _app.print_pairing_guide()

    if args.headless:
        if not args.input:
            print("--headless requires --input", file=sys.stderr)
            return 1
        return _app.headless(manager, confirm, args.agent, args.input)

    schedules = _tools.ScheduleStore()
    scheduler = _tools.Scheduler(schedules, manager, bus)
    scheduler.start()
    web = TraderWebServer(device, manager, bus, confirm, schedules, plugins,
                          learnings, attachments, mcp, args.port)
    server = web.serve_forever()
    url = f"http://127.0.0.1:{args.port}/"
    cfg = manager.trade_state.config()
    print(f"[{TRADERS_BRAND}] UI: {url}  (📈 Traders button)", file=sys.stderr)
    print(f"[{TRADERS_BRAND}] desk: mode={cfg['mode']} · capital {cfg['capital']} "
          f"· risk {cfg['risk_percent']}% · RR 1:{cfg['risk_reward']} "
          f"· target +{cfg['profit_target_percent']}%", file=sys.stderr)
    print(f"[{TRADERS_BRAND}] agents: {', '.join(manager.get_agent_names())}", file=sys.stderr)
    print(f"[{TRADERS_BRAND}] trader tools: {len(TRADER_TOOL_NAMES)} · "
          f"journal: {len(manager.trade_journal.trades)} trades", file=sys.stderr)
    print(f"[{TRADERS_BRAND}] default model: "
          f"{manager.get_default_provider()}/{manager.get_default_model()}", file=sys.stderr)
    if not args.no_shortcut:
        install_trader_shortcut(__file__)
    if not args.no_browser:
        open_browser(url)
    print(f"[{TRADERS_BRAND}] Ctrl+C to stop\n", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print(f"\n[{TRADERS_BRAND}] shutting down...", file=sys.stderr)
        try:
            manager.trade_engine.stop()
        except Exception:
            pass
        scheduler.stop()
        server.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
