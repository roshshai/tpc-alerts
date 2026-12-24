"""
TPC (Trend-Pullback Confluence) signal alerts -> Telegram.

Runs on a schedule (GitHub Actions). Each run:
  1. downloads recent prices from Yahoo Finance for every asset and timeframe,
  2. replays the TPC strategy rules over that history (same logic as the Pine script),
  3. sends a Telegram message for every NEW event: entry signal, TP1 hit, exit,
  4. saves what it has already sent in state.json and logs alerts to signals_log.csv.

Educational tool only. Not financial advice. The backtest found no reliable edge
in these rules: use the alerts for paper trading.
"""
import csv
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta

import numpy as np
import pandas as pd
import yfinance as yf

# ───────────────────────────── Configuration ─────────────────────────────
ASSETS = {
    # name:      Yahoo symbol, kind
    "XAUUSD": ("GC=F", "metal"),     # COMEX gold futures (trades ~$10-40 above spot XAUUSD)
    "XAGUSD": ("SI=F", "metal"),     # COMEX silver futures
    "BTCUSD": ("BTC-USD", "crypto"),
    "NIFTY":  ("^NSEI", "index"),
    "SENSEX": ("^BSESN", "index"),   # moves almost identically to Nifty
}

TIMEFRAMES = {
    #        Yahoo interval, history, bar seconds, mode, higher timeframe
    "5m":  ("5m", "60d", 300, "Active", "60"),
    "15m": ("15m", "60d", 900, "Intraday", "60"),
    "1h":  ("60m", "730d", 3600, "Standard", "D"),
}

MODES = {
    #            rsiLo rsiHi  adx  minConf tp2R maxDayLosses trigLen zoneTol
    "Standard": (38.0, 58.0, 23.0, 1, 2.5, 2, 3, 0.5),
    "Intraday": (35.0, 62.0, 18.0, 0, 2.0, 3, 2, 0.5),
    "Active":   (30.0, 65.0, 15.0, 0, 1.5, 4, 1, 1.0),
}

PB_LOOK = 5          # pullback lookback (bars)
ATR_MULT = 1.5       # ATR stop multiple
TP1_R = 1.0          # TP1 in R
TP1_PCT = 0.5        # fraction closed at TP1
BE_OFFSET_R = 0.1    # stop moves to entry + 0.1R after TP1
WEEK_DD_R = 4.0      # weekly halt after -4R (= 4% at 1% risk)
CONF_TOL_ATR = 0.3
IST = 19800          # IST offset in seconds

STATE_FILE = "state.json"
LOG_FILE = "signals_log.csv"
HEARTBEAT_HOUR_IST = 9   # daily "still running" message after 09:00 IST
CIRCUIT_BREAKER_R = 3.0  # no new TPC signals for the rest of the IST day after -3R in total


# ───────────────────────────── Data ─────────────────────────────
def fetch(interval, period, symbols):
    """Download OHLCV for several symbols in one request. Returns {symbol: DataFrame}."""
    for attempt in range(3):
        try:
            raw = yf.download(symbols, period=period, interval=interval, group_by="ticker",
                              auto_adjust=False, progress=False, threads=False)
            out = {}
            for s in symbols:
                try:
                    df = raw[s].dropna(subset=["Open", "High", "Low", "Close"])
                except KeyError:
                    continue
                if len(df):
                    out[s] = df
            if out:
                for s in [s for s in symbols if s not in out]:   # retry anything the batch left out
                    for retry in range(2):
                        time.sleep(3)
                        try:
                            df = yf.download(s, period=period, interval=interval, auto_adjust=False,
                                             progress=False, multi_level_index=False)
                            df = df.dropna(subset=["Open", "High", "Low", "Close"])
                            if len(df):
                                out[s] = df
                                break
                        except Exception as e:
                            print(f"retry {s} {interval} failed: {e}", file=sys.stderr)
                return out
        except Exception as e:  # network hiccup / rate limit
            print(f"download {interval} attempt {attempt + 1} failed: {e}", file=sys.stderr)
        time.sleep(5 * (attempt + 1))
    return {}


def to_arrays(df, bar_sec, now_ts):
    t = (df.index.tz_convert("UTC") if df.index.tz is not None else df.index.tz_localize("UTC"))
    t = np.array([int(x.timestamp()) for x in t])
    keep = t + bar_sec <= now_ts            # closed bars only
    vol = df["Volume"].fillna(0).to_numpy(float) if "Volume" in df else np.zeros(len(df))
    o = df["Open"].to_numpy(float)[keep]
    h = df["High"].to_numpy(float)[keep]
    l = df["Low"].to_numpy(float)[keep]
    c = df["Close"].to_numpy(float)[keep]
    # Bad-tick filter: cap wicks on candles whose range is > 8x the typical range of the last 50 candles
    rng = h - l
    typical = pd.Series(rng).rolling(50, min_periods=10).median().shift(1).bfill().to_numpy()
    bad = rng > 8 * np.maximum(typical, 1e-12)
    body_hi, body_lo = np.maximum(o, c), np.minimum(o, c)
    h = np.where(bad, np.minimum(h, body_hi + 2 * typical), h)
    l = np.where(bad, np.maximum(l, body_lo - 2 * typical), l)
    return {"t": t[keep], "o": o, "h": h, "l": l, "c": c, "v": vol[keep]}


# ───────────────────────────── Indicators (Pine-equivalent) ─────────────────────────────
def ema(x, n):
    return pd.Series(x).ewm(span=n, adjust=False).mean().to_numpy()


def rma(x, n):
    return pd.Series(x).ewm(alpha=1.0 / n, adjust=False).mean().to_numpy()


def roll_min(x, n):
    return pd.Series(x).rolling(n, min_periods=1).min().to_numpy()


def roll_max(x, n):
    return pd.Series(x).rolling(n, min_periods=1).max().to_numpy()


def htf_bias(t, h, l, c, htf, kind):
    """+1 bull / -1 bear / 0 neutral per chart bar, from the last COMPLETED higher-timeframe bar."""
    if htf == "D":
        off = IST if kind == "index" else (2 * 3600 if kind == "metal" else 0)
        bucket = (t + off) // 86400
    else:  # 60 minutes
        off = -2700 if kind == "index" else 0   # NSE hourly bars start at :15 IST
        bucket = (t + off) // 3600
    df = pd.DataFrame({"b": bucket, "h": h, "l": l, "c": c})
    g = df.groupby("b", sort=True).agg(h=("h", "max"), l=("l", "min"), c=("c", "last"))
    hc, hh, hl = g["c"].to_numpy(), g["h"].to_numpy(), g["l"].to_numpy()
    e50 = ema(hc, 50)
    pos = np.searchsorted(g.index.to_numpy(), bucket)   # index of the bar's own HTF bucket
    bias = np.zeros(len(t), dtype=int)
    for i, k_own in enumerate(pos):
        k = k_own - 1                                    # last completed HTF bar
        if k < 51:
            continue
        if hc[k] > e50[k] and e50[k] > e50[k - 1]:
            bias[i] = 1
        elif hc[k] < e50[k] and e50[k] < e50[k - 1]:
            bias[i] = -1
    return bias


def indicators(d):
    o, h, l, c, v, t = d["o"], d["h"], d["l"], d["c"], d["v"], d["t"]
    n = len(c)
    prev_c = np.concatenate([[c[0]], c[:-1]])
    tr = np.maximum(h - l, np.maximum(abs(h - prev_c), abs(l - prev_c)))
    chg = np.diff(c, prepend=c[0])
    ru, rd = rma(np.maximum(chg, 0), 14), rma(np.maximum(-chg, 0), 14)
    rsi = np.where(rd == 0, 100.0, 100 - 100 / (1 + ru / np.where(rd == 0, 1, rd)))
    up = np.diff(h, prepend=h[0])
    dn = -np.diff(l, prepend=l[0])
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    mdm = np.where((dn > up) & (dn > 0), dn, 0.0)
    atr = rma(tr, 14)
    p, m = 100 * rma(pdm, 14) / atr, 100 * rma(mdm, 14) / atr
    adx = rma(100 * abs(p - m) / np.where(p + m == 0, 1, p + m), 14)
    # VWAP, reset each IST day
    day = (t + IST) // 86400
    hlc3 = (h + l + c) / 3
    pv = pd.Series(hlc3 * v).groupby(day).cumsum().to_numpy()
    cv = pd.Series(v).groupby(day).cumsum().to_numpy()
    vwap = np.where(cv > 0, pv / np.where(cv == 0, 1, cv), np.nan)
    # last confirmed pivot high / low (5 bars each side)
    last_ph, last_pl = np.full(n, np.nan), np.full(n, np.nan)
    ph = pl = np.nan
    for i in range(n):
        if i >= 10:
            pidx = i - 5
            win_h = np.delete(h[i - 10:i + 1], 5)
            win_l = np.delete(l[i - 10:i + 1], 5)
            if h[pidx] > win_h.max():
                ph = h[pidx]
            if l[pidx] < win_l.min():
                pl = l[pidx]
        last_ph[i], last_pl[i] = ph, pl
    hh40, ll40 = roll_max(h, 40), roll_min(l, 40)
    shift = lambda x, k: np.concatenate([np.full(k, np.nan), x[:-k]])
    return {
        "e20": ema(c, 20), "e50": ema(c, 50), "rsi": rsi, "atr": atr, "adx": adx, "vwap": vwap,
        "pbLow": roll_min(l, PB_LOOK), "pbHigh": roll_max(h, PB_LOOK),
        "slLo": roll_min(l, PB_LOOK + 2), "slHi": roll_max(h, PB_LOOK + 2),
        "rsiMin": roll_min(rsi, PB_LOOK), "rsiMax": roll_max(rsi, PB_LOOK),
        "hh40": hh40, "ll40": ll40, "ll40p": shift(ll40, PB_LOOK), "hh40p": shift(hh40, PB_LOOK),
        "mh": {k: shift(roll_max(h, k), 1) for k in (1, 2, 3)},
        "ml": {k: shift(roll_min(l, k), 1) for k in (1, 2, 3)},
        "lastPH": last_ph, "lastPL": last_pl,
    }


# ───────────────────────────── Strategy replay ─────────────────────────────
def in_session(kind, ts):
    m = ((ts + IST) % 86400) // 60
    wd = ((ts + IST) // 86400 + 4) % 7          # 0 = Sunday
    if kind == "metal":
        return 750 <= m < 1290 and 1 <= wd <= 5   # 12:30-21:30 IST, Mon-Fri
    if kind == "index":
        return 570 <= m < 900                     # 09:30-15:00 IST
    return True


def fmt(x):
    return f"{x:,.2f}"


def ist(ts):
    return datetime.fromtimestamp(ts + IST, tz=timezone.utc).strftime("%d %b %H:%M IST")


def replay(name, kind, tf, d, raw=False):
    """Replay the strategy; return (events, open_position_text)."""
    _, _, bar_sec, mode, htf = TIMEFRAMES[tf]
    rsi_lo, rsi_hi, adx_min, min_conf, tp2_r, max_dl, trig, zone = MODES[mode]
    session_filter = bar_sec <= 3600
    t, o, h, l, c = d["t"], d["o"], d["h"], d["l"], d["c"]
    n = len(c)
    if n < 300:
        return [] if raw else ([], None)
    I = indicators(d)
    bias = htf_bias(t, h, l, c, htf, kind)
    day = (t + IST) // 86400
    is_idx = kind == "index"
    tag = f"{name} ({tf} · {mode})"

    events = []
    raw_sigs = []                     # raw=True: every bar that meets the entry rules
    pos = pending = 0
    entry = stop = sl0 = R = t1 = t2 = realized = 0.0
    entry_ts = 0
    done1 = False
    p_sl = 0.0
    cur_day, day_losses, eq_r, week, week_start = -1, 0, 0.0, -1, 0.0

    for i in range(250, n):
        close_ts = int(t[i]) + bar_sec
        if day[i] != cur_day:
            cur_day, day_losses = day[i], 0
        wk = (day[i] - 4) // 7
        if wk != week:
            week, week_start = wk, eq_r

        if pending:                       # fill at this bar's open
            pos, pending = pending, 0
            entry, sl0 = o[i], p_sl
            entry_ts = int(t[i])
            R = pos * (entry - sl0)
            if R <= 0:
                pos = 0
            else:
                stop = sl0
                t1 = entry + pos * TP1_R * R
                t2 = entry + pos * tp2_r * R
                done1, realized = False, 0.0

        if pos:
            exit_px, why = None, ""
            if (pos > 0 and l[i] <= stop) or (pos < 0 and h[i] >= stop):
                exit_px = min(o[i], stop) if pos > 0 else max(o[i], stop)
                why = "breakeven stop" if done1 else "stop loss"
            else:
                if not done1 and ((pos > 0 and h[i] >= t1) or (pos < 0 and l[i] <= t1)):
                    realized += TP1_PCT * TP1_R
                    done1 = True
                    stop = entry + pos * BE_OFFSET_R * R
                    events.append((close_ts, "TP1",
                                   f"TP1 HIT {tag}\n{fmt(t1)} reached: 50% closed at +1R.\n"
                                   f"Stop moved to {fmt(stop)} (breakeven).\nRunner target TP2 {fmt(t2)}",
                                   {"TP1 hit": t1, "New stop": stop, "TP2": t2}))
                if done1 and ((pos > 0 and h[i] >= t2) or (pos < 0 and l[i] <= t2)):
                    exit_px, why = t2, "TP2 target"
                elif is_idx and session_filter and ((close_ts + IST) % 86400) // 60 >= 915:
                    exit_px, why = c[i], "15:15 square-off"
            if exit_px is not None:
                rem = (1 - TP1_PCT) if done1 else 1.0
                r = realized + rem * pos * (exit_px - entry) / R
                eq_r += r
                if r < -0.5:
                    day_losses += 1
                side = "LONG" if pos > 0 else "SHORT"
                events.append((close_ts, "EXIT",
                               f"EXIT {tag} {side}\nClosed at {fmt(exit_px)} by {why}.\n"
                               f"Trade result: {r:+.2f}R (before costs)", {"Closed at": exit_px}))
                pos = 0

        if pos or pending:
            continue
        if session_filter and not in_session(kind, int(t[i])):
            continue
        if not raw and (day_losses >= max_dl or eq_r < week_start - WEEK_DD_R):
            continue
        b = bias[i]
        if b == 0 or I["adx"][i] < adx_min or i < 1:
            continue
        atr, e20, e50, C, O = I["atr"][i], I["e20"][i], I["e50"][i], c[i], o[i]
        tol = CONF_TOL_ATR * atr
        vw = I["vwap"][i]
        near = lambda x, lvl: (not np.isnan(lvl)) and abs(x - lvl) <= tol

        if b > 0:
            pbl = I["pbLow"][i]
            if not (e20 > e50 and C > e50 and pbl <= e20 + 0.1 * atr and pbl >= e50 - zone * atr):
                continue
            rm = I["rsiMin"][i]
            if not (rsi_lo <= rm <= rsi_hi and I["rsi"][i] > I["rsi"][i - 1]):
                continue
            eng = C > O and c[i - 1] < o[i - 1] and C >= o[i - 1] and O <= c[i - 1]
            if not (eng or C > I["mh"][trig][i]):
                continue
            hi, lo = I["hh40"][i], I["ll40p"][i]
            conf = int(near(pbl, I["lastPH"][i]) or near(pbl, I["lastPL"][i])) \
                + int(pbl <= hi - 0.5 * (hi - lo) + tol and pbl >= hi - 0.618 * (hi - lo) - tol) \
                + int(is_idx and near(pbl, vw))
            if conf < min_conf:
                continue
            if is_idx and not np.isnan(vw) and C <= vw:
                continue
            p_sl = min(I["slLo"][i], C - ATR_MULT * atr)
            if raw:
                raw_sigs.append((i, 1, C, p_sl))
                continue
            pending = 1
            r_ = C - p_sl
            events.append((close_ts, "SIGNAL",
                           f"BUY {tag}\nEntry ~{fmt(C)}\nSL {fmt(p_sl)}\n"
                           f"TP1 {fmt(C + TP1_R * r_)} (1R, close 50%)\nTP2 {fmt(C + tp2_r * r_)} ({tp2_r:g}R)\n"
                           f"Signal bar closed {ist(close_ts)}",
                           {"Entry ~": C, "SL": p_sl, "TP1": C + TP1_R * r_, "TP2": C + tp2_r * r_}))
        else:
            pbh = I["pbHigh"][i]
            if not (e20 < e50 and C < e50 and pbh >= e20 - 0.1 * atr and pbh <= e50 + zone * atr):
                continue
            rx = I["rsiMax"][i]
            if not (100 - rsi_hi <= rx <= 100 - rsi_lo and I["rsi"][i] < I["rsi"][i - 1]):
                continue
            eng = C < O and c[i - 1] > o[i - 1] and C <= o[i - 1] and O >= c[i - 1]
            if not (eng or C < I["ml"][trig][i]):
                continue
            lo, hi = I["ll40"][i], I["hh40p"][i]
            conf = int(near(pbh, I["lastPL"][i]) or near(pbh, I["lastPH"][i])) \
                + int(pbh >= lo + 0.5 * (hi - lo) - tol and pbh <= lo + 0.618 * (hi - lo) + tol) \
                + int(is_idx and near(pbh, vw))
            if conf < min_conf:
                continue
            if is_idx and not np.isnan(vw) and C >= vw:
                continue
            p_sl = max(I["slHi"][i], C + ATR_MULT * atr)
            if raw:
                raw_sigs.append((i, -1, C, p_sl))
                continue
            pending = -1
            r_ = p_sl - C
            events.append((close_ts, "SIGNAL",
                           f"SELL {tag}\nEntry ~{fmt(C)}\nSL {fmt(p_sl)}\n"
                           f"TP1 {fmt(C - TP1_R * r_)} (1R, close 50%)\nTP2 {fmt(C - tp2_r * r_)} ({tp2_r:g}R)\n"
                           f"Signal bar closed {ist(close_ts)}",
                           {"Entry ~": C, "SL": p_sl, "TP1": C - TP1_R * r_, "TP2": C - tp2_r * r_}))

    if raw:
        return raw_sigs
    open_txt = None
    if pos:
        open_txt = (f"{tag}: {'LONG' if pos > 0 else 'SHORT'} from {fmt(entry)} ({ist(entry_ts)}), "
                    f"stop {fmt(stop)}{' (BE)' if done1 else ''}, TP2 {fmt(t2)}, last {fmt(c[-1])}")
    elif pending:
        open_txt = f"{tag}: {'BUY' if pending > 0 else 'SELL'} signal waiting to fill"
    return events, open_txt


# ───────────────────────────── Telegram, state, log ─────────────────────────────
def send(text):
    token, chat = os.environ.get("TELEGRAM_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("[dry run]\n" + text + "\n")
        return True
    data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
    for attempt in range(3):
        try:
            with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=20) as r:
                return r.status == 200
        except Exception as e:
            detail = ""
            try:
                detail = " - " + e.read().decode()[:200]          # Telegram's own explanation
            except Exception:
                pass
            print(f"telegram attempt {attempt + 1} failed: {e}{detail}", file=sys.stderr)
            time.sleep(3)
    return False


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"last_event": {}, "last_heartbeat": "", "sent_since_heartbeat": 0}


def save_state(s):
    with open(STATE_FILE, "w") as f:
        json.dump(s, f, indent=1, sort_keys=True)


def log_row(ts, asset, tf, kind, text):
    new = not os.path.exists(LOG_FILE)
    with open(LOG_FILE, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time_ist", "asset", "timeframe", "event", "details"])
        w.writerow([ist(ts), asset, tf, kind, text.replace("\n", " | ")])


# ───────────────────────────── Main ─────────────────────────────
# ───────────────────────────── Spot conversion (gold / silver) ─────────────────────────────
SPOT_API = {"XAUUSD": ("GC=F", "XAU"), "XAGUSD": ("SI=F", "XAG")}
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36",
      "Accept": "application/json"}


def _get_json(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)


def spot_price(metal):
    """Spot price for XAU or XAG, trying three free sources in turn. Returns None if all fail."""
    sources = [
        # Swissquote public quote feed: list of platforms, each with bid/ask
        ("swissquote", f"https://forex-data-feed.swissquote.com/public-quotes/bboquotes/instrument/{metal}/USD",
         lambda d: (d[0]["spreadProfilePrices"][0]["bid"] + d[0]["spreadProfilePrices"][0]["ask"]) / 2),
        ("gold-api", f"https://api.gold-api.com/price/{metal}", lambda d: d["price"]),
        ("goldprice.org", "https://data-asg.goldprice.org/dbXRates/USD",
         lambda d: d["items"][0]["xauPrice" if metal == "XAU" else "xagPrice"]),
    ]
    for name, url, pick in sources:
        try:
            v = float(pick(_get_json(url)))
            if v > 0:
                return v
        except Exception as e:
            print(f"spot {metal} via {name} failed: {e}", file=sys.stderr)
    return None


def spot_gaps():
    """Current futures-minus-spot gap for gold and silver, e.g. {"XAUUSD": 23.4}. Missing on failure."""
    gaps = {}
    try:
        fut = yf.download([f for f, _ in SPOT_API.values()], period="1d", interval="1m",
                          group_by="ticker", auto_adjust=False, progress=False, threads=False)
    except Exception as e:
        print(f"futures quote failed: {e}", file=sys.stderr)
        return gaps
    for name, (fsym, metal) in SPOT_API.items():
        try:
            f_last = float(fut[fsym]["Close"].dropna().iloc[-1])
            spot = spot_price(metal)
            if spot is None:
                continue                          # keep using the saved gap readings
            gap = f_last - spot
            if abs(gap) < 0.03 * spot:            # sanity check: ignore obviously bad quotes
                gaps[name] = gap
        except Exception as e:
            print(f"spot gap {name} failed: {e}", file=sys.stderr)
    return gaps


def smooth_gaps(state, fresh):
    """Keep the last 12 readings per metal and use their median (fetch-timing noise cancels out)."""
    hist = state.setdefault("gap_hist", {})
    out = {}
    for name in SPOT_API:
        h = hist.get(name, [])
        if name in fresh:
            h = (h + [round(fresh[name], 3)])[-12:]
        hist[name] = h
        if h:
            out[name] = float(np.median(h))
    return out


def spot_block(name, levels, gaps):
    if name not in gaps or not levels:
        return ""
    g = gaps[name]
    lines = "\n".join(f"{k} {fmt(v - g)}" for k, v in levels.items())
    return (f"\n\nSpot {name} equivalent (futures {g:+.2f} vs spot):\n{lines}")


def manage(name, kind, tf, d, ks, now, gaps, outbox, guard=None, today=None):
    """Stateful trade tracking for one asset/timeframe. ks = this key's saved state (modified in place)."""
    _, _, bar_sec, mode, _ = TIMEFRAMES[tf]
    _, _, _, _, tp2_r, max_dl, _, _ = MODES[mode]
    t, o, h, l, c = d["t"], d["o"], d["h"], d["l"], d["c"]
    if len(t) < 300:
        return
    tag = f"{name} ({tf} · {mode})"
    is_idx = kind == "index"
    max_age = 3 * bar_sec + 1800
    last_bar = ks.get("last_bar")
    if last_bar is None:                      # first run for this key: start tracking from now
        ks["last_bar"] = int(t[-1])
        ks["trade"] = None
        return
    new_idx = [i for i in range(len(t)) if int(t[i]) > last_bar]
    if not new_idx:
        return
    sigs = {i: (side, C, sl) for i, side, C, sl in replay(name, kind, tf, d, raw=True) if i >= new_idx[0]}

    def emit(ts, kind_ev, text, levels):
        if now - ts <= max_age:
            outbox.append((ts, name, tf, kind_ev, text + spot_block(name, levels, gaps)))

    for i in new_idx:
        close_ts = int(t[i]) + bar_sec
        day = (int(t[i]) + IST) // 86400
        if ks.get("day") != day:
            ks["day"], ks["day_losses"] = day, 0
        tr = ks.get("trade")
        if tr and not tr["filled"]:           # fill at this bar's open
            side, entry = tr["side"], float(o[i])
            R = side * (entry - tr["sl"])
            if R <= 0:
                ks["trade"] = tr = None
            else:
                tr.update(filled=True, entry=entry, R=R, stop=tr["sl"], done1=False, realized=0.0,
                          t1=entry + side * TP1_R * R, t2=entry + side * tp2_r * R, opened=int(t[i]))
        if tr and tr["filled"]:
            side, R, entry = tr["side"], tr["R"], tr["entry"]
            exit_px, why = None, ""
            if (side > 0 and l[i] <= tr["stop"]) or (side < 0 and h[i] >= tr["stop"]):
                exit_px = min(o[i], tr["stop"]) if side > 0 else max(o[i], tr["stop"])
                why = "breakeven stop" if tr["done1"] else "stop loss"
            else:
                if not tr["done1"] and ((side > 0 and h[i] >= tr["t1"]) or (side < 0 and l[i] <= tr["t1"])):
                    tr["realized"] += TP1_PCT * TP1_R
                    tr["done1"] = True
                    tr["stop"] = entry + side * BE_OFFSET_R * R
                    emit(close_ts, "TP1", f"TP1 HIT {tag}\n{fmt(tr['t1'])} reached: 50% closed at +1R.\n"
                         f"Stop moved to {fmt(tr['stop'])} (breakeven).\nRunner target TP2 {fmt(tr['t2'])}",
                         {"TP1 hit": tr["t1"], "New stop": tr["stop"], "TP2": tr["t2"]})
                if tr["done1"] and ((side > 0 and h[i] >= tr["t2"]) or (side < 0 and l[i] <= tr["t2"])):
                    exit_px, why = tr["t2"], "TP2 target"
                elif is_idx and bar_sec <= 3600 and ((close_ts + IST) % 86400) // 60 >= 915:
                    exit_px, why = float(c[i]), "15:15 square-off"
            if exit_px is not None:
                rem = (1 - TP1_PCT) if tr["done1"] else 1.0
                r = tr["realized"] + rem * side * (exit_px - entry) / R
                if r < -0.5:
                    ks["day_losses"] = ks.get("day_losses", 0) + 1
                if guard is not None and day == today:
                    guard["r"] = guard.get("r", 0.0) + r
                emit(close_ts, "EXIT", f"EXIT {tag} {'LONG' if side > 0 else 'SHORT'}\nClosed at {fmt(exit_px)} by {why}.\n"
                     f"Trade result: {r:+.2f}R (before costs)", {"Closed at": exit_px})
                ks["trade"] = tr = None
        paused = guard is not None and day == today and guard.get("r", 0.0) <= -CIRCUIT_BREAKER_R
        if tr is None and i in sigs and ks.get("day_losses", 0) < max_dl and not paused:
            side, C, sl = sigs[i]
            r_ = side * (C - sl)
            ks["trade"] = {"side": side, "sl": float(sl), "filled": False, "signal_close": float(C)}
            word = "BUY" if side > 0 else "SELL"
            tp1, tp2 = C + side * TP1_R * r_, C + side * tp2_r * r_
            emit(close_ts, "SIGNAL", f"{word} {tag}\nEntry ~{fmt(C)}\nSL {fmt(sl)}\n"
                 f"TP1 {fmt(tp1)} (1R, close 50%)\nTP2 {fmt(tp2)} ({tp2_r:g}R)\nSignal bar closed {ist(close_ts)}",
                 {"Entry ~": C, "SL": sl, "TP1": tp1, "TP2": tp2})
        ks["last_bar"] = int(t[i])


def main():
    now = int(time.time())
    state = load_state()
    upgraded = "keys" not in state
    if upgraded:                               # older state format: start clean
        state = {"keys": {}, "last_heartbeat": state.get("last_heartbeat", ""),
                 "sent_since_heartbeat": state.get("sent_since_heartbeat", 0), "gap_hist": {}}
    wanted = [x.strip() for x in os.environ.get("TIMEFRAMES", "5m,15m,1h").split(",") if x.strip() in TIMEFRAMES]
    gaps = smooth_gaps(state, spot_gaps())
    errors, outbox = [], []
    today = (now + IST) // 86400
    guard = state.setdefault("guard", {})
    if guard.get("day") != today:
        guard.clear()
        guard["day"] = today

    for tf in wanted:
        interval, period, bar_sec, _, _ = TIMEFRAMES[tf]
        data = fetch(interval, period, [sym for sym, _ in ASSETS.values()])
        for name, (sym, kind) in ASSETS.items():
            key = f"{name}|{tf}"
            if sym not in data:
                errors.append(key)
                continue
            try:
                manage(name, kind, tf, to_arrays(data[sym], bar_sec, now),
                       state["keys"].setdefault(key, {}), now, gaps, outbox, guard, today)
            except Exception as e:
                print(f"{key} failed: {e}", file=sys.stderr)
                errors.append(key)

    for ts, name, tf, kind_ev, text in sorted(outbox, key=lambda e: e[0]):   # stable: keeps TP1 before EXIT
        if send(text):
            log_row(ts, name, tf, kind_ev, text)
            state["sent_since_heartbeat"] = state.get("sent_since_heartbeat", 0) + 1

    if guard.get("r", 0.0) <= -CIRCUIT_BREAKER_R and not guard.get("notified"):
        if send(f"TPC circuit breaker: today's result is {guard['r']:+.2f}R.\n"
                "No new TPC signals until tomorrow (IST). Open trades are still tracked."):
            guard["notified"] = True

    if upgraded:
        send("TPC alerts updated: trades are now tracked one at a time per asset and timeframe "
             "(no repeat signals), and the gold/silver spot gap is smoothed.\nTracking restarts from now.\n"
             "Watching: " + ", ".join(ASSETS) + " on " + ", ".join(wanted))

    today_ist = datetime.fromtimestamp(now + IST, tz=timezone.utc)
    if today_ist.hour >= HEARTBEAT_HOUR_IST and state.get("last_heartbeat") != today_ist.strftime("%Y-%m-%d"):
        open_lines = []
        for key, ks in sorted(state["keys"].items()):
            tr = ks.get("trade")
            if not tr:
                continue
            name, tf = key.split("|")
            if tr["filled"]:
                open_lines.append(f"{name} {tf}: {'LONG' if tr['side'] > 0 else 'SHORT'} from {fmt(tr['entry'])}, "
                                  f"stop {fmt(tr['stop'])}{' (BE)' if tr['done1'] else ''}, "
                                  f"TP1 {fmt(tr['t1'])}{' (hit, half closed)' if tr['done1'] else ''}, TP2 {fmt(tr['t2'])}")
            else:
                open_lines.append(f"{name} {tf}: {'BUY' if tr['side'] > 0 else 'SELL'} signal waiting to fill")
        msg = (f"TPC alerts running ({today_ist.strftime('%d %b')}).\n"
               f"Alerts since last check-in: {state.get('sent_since_heartbeat', 0)}\n"
               + ("Open positions:\n" + "\n".join(open_lines) if open_lines else "No open positions.")
               + "".join(f"\n{n} futures-spot gap {g:+.2f} (subtract from futures levels for spot)" for n, g in gaps.items())
               + (f"\nData problems: {', '.join(errors)}" if errors else ""))
        if send(msg):
            state["last_heartbeat"] = today_ist.strftime("%Y-%m-%d")
            state["sent_since_heartbeat"] = 0

    save_state(state)
    if errors:
        print("Data unavailable for: " + ", ".join(errors), file=sys.stderr)


if __name__ == "__main__":
    main()
