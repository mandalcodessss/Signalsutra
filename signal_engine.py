"""White-label Nifty 50 intraday ORB signal engine — anti-fakeout v3 (bucketed confluence).

Zero brand references. Uses the 5m candle + indicator pipeline from tools.py:
    d = tools.get_candles("^NSEI", "5d", "5m", INDICATOR_REQUESTS)

Entry pipeline (all gates required, same contract as v2):
  1. 15-minute Opening Range from the 09:15 / 09:20 / 09:25 IST bars.
  2. Close-based breakout beyond OR High/Low with BREAKOUT_BUF_PCT (0.07%) buffer.
  3. EMA9 vs inline EMA21 stack, SuperTrend side, RSI9 band, ADX14 >= MIN_ADX.
  4. ATR regime gate: OR width must sit within [OR_ATR_MIN, OR_ATR_MAX] x ATR14
     (skips dead/choppy and panic-gap days).
  5. Bucketed confluence score (0-100) across five independent families:
        structure  30%  (VWAP side, EMA stack, SuperTrend)
        momentum   25%  (RSI level + slope, MACD histogram, ROC5)
        trend      20%  (ADX level + slope)
        quality    15%  (body/range, close position, volume vs 20-bar mean)
        context    10%  (vs prior-day close, vs day open)
     Requires >= MIN_BUCKETS buckets aligned (>= 0.6) AND score >= MIN_SCORE.
     Correlated trend factors are capped inside their own bucket so the same
     underlying move is never counted three times.
  6. Anti-whipsaw: COOLDOWN_SEC same-side cooldown + MAX_PER_SIDE_PER_DAY cap.
     (Callers must persist emitted signals — see orb_notified in the DB layer.)

Exit simulation (historical text) and live tracked-trade exit checks share one
ordered rule set: buffered index SL -> SuperTrend flip -> ATR/RSI target (>=15m)
-> MAX_HOLD time stop -> session close.
"""
from datetime import datetime, timezone
import logging
import math
import os

log = logging.getLogger("signal_engine")

# Tunable parameters (override via environment variables)
BREAKOUT_BUF_PCT = float(os.getenv("SIG_BREAKOUT_BUF_PCT", "0.0007"))  # 0.07% (~18 pts on 25k)
SL_BUF_PCT = float(os.getenv("SIG_SL_BUF_PCT", "0.0008"))              # 0.08% (~20 pts on 25k)
MIN_ADX = float(os.getenv("SIG_MIN_ADX", "20"))
MIN_SCORE = int(os.getenv("SIG_MIN_SCORE", "70"))                      # v3 bucketed gate (was 55 additive)
MIN_BUCKETS = int(os.getenv("SIG_MIN_BUCKETS", "4"))                   # of 5 confluence families
COOLDOWN_SEC = int(os.getenv("SIG_COOLDOWN_SEC", "1200"))              # 20 min same-side cooldown
MAX_PER_SIDE_PER_DAY = int(os.getenv("SIG_MAX_PER_SIDE", "2"))
MAX_HOLD_SEC = int(os.getenv("SIG_MAX_HOLD_SEC", "2700"))              # 45 min max hold
OR_ATR_MIN = float(os.getenv("SIG_OR_ATR_MIN", "0.35"))                # OR too tight -> no edge
OR_ATR_MAX = float(os.getenv("SIG_OR_ATR_MAX", "2.5"))                 # OR too wild -> panic regime
TARGET_ATR_MULT = float(os.getenv("SIG_TARGET_ATR_MULT", "1.5"))       # ATR target distance
VOL_SMA_WINDOW = 20
BUCKET_MIN = 0.6

# Indicator requests shared by the app layer (single get_candles call).
# compute() keys outputs by name, so EMA9 comes from the pipeline and EMA21
# is replicated inline below (identical alpha=2/22, first-value seed).
INDICATOR_REQUESTS = [("EMA", 9), ("RSI", 9), ("ADX", 14), ("SUPERTREND", 10),
                      ("MACD", 12), ("ATR", 14), ("ROC", 5), ("VWAP", 1)]

WEIGHTS = {"structure": 0.30, "momentum": 0.25, "trend": 0.20, "quality": 0.15, "context": 0.10}


def _finite(*vals):
    return all(v is not None and math.isfinite(v) for v in vals)


def suggest_lots(entry_price, sl_lvl):
    """Estimate risk-capped NIFTY option lots using ATM ~0.50 delta proxy."""
    capital = float(os.getenv("CAPITAL_BASE", "100000"))
    risk_pct = float(os.getenv("RISK_PER_TRADE_PCT", "0.02"))
    lot_size = int(os.getenv("NIFTY_LOT_SIZE", "65"))          # matches tools.LOT_SIZES (^NSEI = 65, 2026)
    max_risk = max(500.0, capital * risk_pct)
    pts_risk = max(15.0, abs(entry_price - sl_lvl))
    est_opt_risk_per_lot = pts_risk * 0.50 * lot_size
    lots = max(1, min(10, int(max_risk // est_opt_risk_per_lot)))
    return lots, int(round(max_risk)), lot_size


def _prior_vol_sma(candles, window=VOL_SMA_WINDOW):
    """time -> mean volume of the `window` bars strictly before it (None when unknown/zero)."""
    vols = [max(0.0, float(b.get("volume") or 0.0)) for b in candles]
    prefix = [0.0]
    for v in vols:
        prefix.append(prefix[-1] + v)
    out = {}
    for i in range(window, len(candles)):
        mean = (prefix[i] - prefix[i - window]) / window
        if mean > 0:
            out[candles[i]["time"]] = mean
    return out


def confluence_score(cp, k):
    """Bucketed 0-100 score + count of aligned buckets (>= BUCKET_MIN each).

    `k` holds raw components; None = unavailable (bucket renormalises around it).
    """
    sign = 1 if cp == "CE" else -1
    close = k["close"]

    # --- structure (30%): VWAP side + hard-gated EMA stack + SuperTrend ---
    s_parts = []
    vwap = k.get("vwap")
    if _finite(vwap):
        s_parts.append(1.0 if sign * (close - vwap) > 0 else 0.0)
    s_parts.extend([1.0, 1.0])          # EMA stack + SuperTrend already hard-gated
    structure = sum(s_parts) / len(s_parts)

    # --- momentum (25%): RSI level + slope, MACD histogram, ROC5 ---
    m_parts = []
    rsi = k.get("rsi")
    if _finite(rsi):
        if cp == "CE":
            m_parts.append(1.0 if 55 <= rsi <= 70 else 0.55)
        else:
            m_parts.append(1.0 if 30 <= rsi <= 45 else 0.55)
    rsi_prev = k.get("rsi_prev")
    if _finite(rsi, rsi_prev):
        d = rsi - rsi_prev
        if cp == "CE":
            m_parts.append(1.0 if d > 0.5 else (0.5 if d >= -0.5 else 0.0))
        else:
            m_parts.append(1.0 if d < -0.5 else (0.5 if d <= 0.5 else 0.0))
    hist = k.get("macd_hist")
    if _finite(hist):
        m_parts.append(1.0 if (hist > 0 if cp == "CE" else hist < 0) else 0.0)
    roc = k.get("roc")
    if _finite(roc):
        m_parts.append(1.0 if (roc > 0 if cp == "CE" else roc < 0) else 0.0)
    momentum = sum(m_parts) / len(m_parts) if m_parts else 0.5

    # --- trend strength (20%): ADX level + slope ---
    adx, adx_prev = k.get("adx"), k.get("adx_prev")
    lvl = 1.0 if _finite(adx) and adx >= 25 else 0.6
    if _finite(adx, adx_prev):
        d = adx - adx_prev
        slope = 1.0 if d > 0.5 else (0.5 if d >= -0.5 else 0.0)
        trend = (lvl + slope) / 2
    else:
        trend = lvl

    # --- breakout quality (15%): body/range, close position, volume participation ---
    q_parts = []
    rng = k.get("rng") or 0.0
    if rng > 0:
        body_ratio = min(1.0, (k.get("body") or 0.0) / rng)
        q_parts.append(1.0 if body_ratio >= 0.6 else body_ratio / 0.6)
        pos = (k.get("close_pos") or 0.0) / rng
        q_parts.append(1.0 if pos >= 0.7 else max(0.0, pos / 0.7))
    vol, vol_sma = k.get("vol") or 0.0, k.get("vol_sma")
    if vol > 0 and _finite(vol_sma) and vol_sma > 0:
        r = vol / vol_sma
        q_parts.append(1.0 if r >= 1.5 else (0.6 if r >= 1.0 else 0.25))
    quality = sum(q_parts) / len(q_parts) if q_parts else 0.5

    # --- context (10%): vs prior-day close, vs today's open ---
    c_parts = []
    prev_close, day_open = k.get("prev_close"), k.get("day_open")
    if _finite(prev_close):
        c_parts.append(1.0 if sign * (close - prev_close) > 0 else 0.0)
    if _finite(day_open):
        c_parts.append(1.0 if sign * (close - day_open) > 0 else 0.0)
    context = sum(c_parts) / len(c_parts) if c_parts else 0.5

    detail = {"structure": round(structure, 3), "momentum": round(momentum, 3),
              "trend": round(trend, 3), "quality": round(quality, 3), "context": round(context, 3)}
    aligned = sum(1 for v in detail.values() if v >= BUCKET_MIN)
    raw = sum(WEIGHTS[b] * detail[b] for b in WEIGHTS)
    score = max(0, min(100, int(round(100 * raw))))
    return score, aligned, detail


def _find_exit(entry_t, cp, sl_lvl, entry_close, atr_entry, session_bars, st_map, rsi_map):
    """First exit hit after entry_t. Returns (exit_ts, reason) or (None, '')."""
    op = "<" if cp == "CE" else ">"
    for b2 in session_bars:
        t2 = b2["time"]
        if t2 <= entry_t:
            continue
        st2 = st_map.get(t2)
        rsi2 = rsi_map.get(t2)
        if (cp == "CE" and b2["low"] <= sl_lvl) or (cp == "PE" and b2["high"] >= sl_lvl):
            return t2, f"SL Index {op} {sl_lvl:.2f}"
        if st2 is not None and math.isfinite(st2) and (
                (cp == "CE" and b2["close"] < st2) or (cp == "PE" and b2["close"] > st2)):
            return t2, f"Trend exit @ {b2['close']:.2f}"
        if t2 - entry_t >= 900:  # 15-minute minimum hold before target exits
            hit = False
            if _finite(atr_entry) and atr_entry > 0:
                tgt = entry_close + TARGET_ATR_MULT * atr_entry if cp == "CE" else entry_close - TARGET_ATR_MULT * atr_entry
                hit = (b2["high"] >= tgt) if cp == "CE" else (b2["low"] <= tgt)
            if not hit and rsi2 is not None and math.isfinite(rsi2):
                hit = (cp == "CE" and rsi2 >= 76) or (cp == "PE" and rsi2 <= 24)
            if hit:
                return t2, f"Target @ {b2['close']:.2f}"
        if t2 - entry_t >= MAX_HOLD_SEC:
            return t2, f"Time exit @ {b2['close']:.2f}"
    return None, ""


def scan_nifty_signals(candle_data, target_day_str, target_start, cutoff_ts, today_str):
    """Scan a 5m Nifty candle payload and return structured anti-fakeout signals.

    Args:
        candle_data: dict returned by tools.get_candles("^NSEI", "5d", "5m", INDICATOR_REQUESTS)
        target_day_str: "YYYY-MM-DD" in IST
        target_start: shifted epoch of target_day 00:00 IST (epoch as-if-UTC, +19800 convention)
        cutoff_ts: shifted epoch cutoff (now + 19800) so forming bars are excluded
        today_str: current IST date string ("YYYY-MM-DD")

    Returns:
        (resolved_day_str, signals_list). Each signal dict:
        {day, bar_ts, strike, cp, entry_spot, sl_level, score, adx, rsi,
         buckets, suggested_lots, text}
    """
    if not candle_data or not candle_data.get("candles"):
        return (None, [])

    candles = candle_data["candles"]
    bars = {
        b["time"]: b
        for b in candles
        if target_start + 33300 <= b["time"] < target_start + 55800 and b["time"] + 300 <= cutoff_ts
    }
    if not bars:
        # Fallback is live-mode only: it may resolve to "today" (forming-bar cutoff
        # quirks), never to any other day. Requesting a day with no completed bars
        # (pre-market, stale feed, future/holiday target) must return no signals —
        # otherwise yesterday's breakouts would replay as fresh alerts.
        latest_ts = max(b["time"] for b in candles)
        latest_dt = datetime.fromtimestamp(latest_ts, tz=timezone.utc)
        resolved_day = latest_dt.strftime("%Y-%m-%d")
        if resolved_day != today_str or target_day_str != today_str:
            return (resolved_day, [])
        target_day_str = resolved_day
        target_start = int(latest_dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        bars = {
            b["time"]: b
            for b in candles
            if target_start + 33300 <= b["time"] < target_start + 55800
        }

    # 15-minute Opening Range (09:15, 09:20, 09:25 IST)
    opening = [bars.get(target_start + offset) for offset in (33300, 33600, 33900)]
    if not all(opening):
        return (target_day_str, [])

    or_high = max(b["high"] for b in opening)
    or_low = min(b["low"] for b in opening)
    bull_trigger = or_high * (1.0 + BREAKOUT_BUF_PCT)
    bear_trigger = or_low * (1.0 - BREAKOUT_BUF_PCT)

    inds = candle_data.get("indicators") or {}
    ema_map = {p["time"]: p["value"] for p in inds.get("EMA", [])}
    rsi_map = {p["time"]: p["value"] for p in inds.get("RSI", [])}
    adx_map = {p["time"]: p["value"] for p in (inds.get("ADX") or {}).get("ADX", [])}
    st_map = {p["time"]: p["value"] for p in inds.get("SUPERTREND", [])}
    macd_map = {p["time"]: p["value"] for p in (inds.get("MACD") or {}).get("histogram", [])}
    atr_map = {p["time"]: p["value"] for p in inds.get("ATR", [])}
    roc_map = {p["time"]: p["value"] for p in inds.get("ROC", [])}
    vwap_map = {p["time"]: p["value"] for p in inds.get("VWAP", [])}

    session_bars = sorted(bars.values(), key=lambda x: x["time"])
    session_ended = bool(
        session_bars and (session_bars[-1]["time"] >= target_start + 54900 or target_day_str != today_str)
    )

    # --- ATR regime gate on the OR width (fail-open when ATR unavailable) ---
    atr_ref = None
    for b in session_bars[:6]:
        a = atr_map.get(b["time"])
        if _finite(a) and a > 0:
            atr_ref = a
            break
    if atr_ref is not None:
        or_width = or_high - or_low
        if not (OR_ATR_MIN * atr_ref <= or_width <= OR_ATR_MAX * atr_ref):
            log.info("regime gate: OR width %.2f outside [%.2f, %.2f] x ATR %.2f on %s — no entries",
                     or_width, OR_ATR_MIN, OR_ATR_MAX, atr_ref, target_day_str)
            return (target_day_str, [])

    # Context references: prior session close + today's open
    prior = [b for b in candles if b["time"] < target_start]
    prev_close = prior[-1]["close"] if prior else None
    day_open = opening[0]["open"]
    vol_sma_map = _prior_vol_sma(candles)

    slow_ema = None
    signals = []
    last_side_ts = {"CE": -1, "PE": -1}
    side_count = {"CE": 0, "PE": 0}

    for idx, b in enumerate(candles, 1):
        t, c = b["time"], b["close"]
        slow_ema = c if slow_ema is None else slow_ema + (c - slow_ema) * 2.0 / 22.0
        # Wait until 09:30 IST (34200s) and stop entries at 15:10 IST (54600s)
        if idx < 21 or t not in bars or t < target_start + 34200 or t > target_start + 54600:
            continue

        fast = ema_map.get(t)
        rsi = rsi_map.get(t)
        adx = adx_map.get(t)
        st = st_map.get(t)
        if not _finite(fast, rsi, adx, st):
            continue
        if adx < MIN_ADX:
            continue

        # Direction hard gates (v2-compatible): buffered trigger + 4-way alignment
        if c > bull_trigger and c > fast > slow_ema and c > st and 50 <= rsi <= 78:
            cp = "CE"
        elif c < bear_trigger and c < fast < slow_ema and c < st and 22 <= rsi <= 50:
            cp = "PE"
        else:
            continue

        # Anti-whipsaw: cooldown & per-side daily cap
        if side_count[cp] >= MAX_PER_SIDE_PER_DAY:
            continue
        if last_side_ts[cp] >= 0 and (t - last_side_ts[cp]) < COOLDOWN_SEC:
            continue

        # --- v3 bucketed confluence ---
        rng = b["high"] - b["low"]
        comps = {
            "close": c,
            "vwap": vwap_map.get(t),
            "rsi": rsi,
            "rsi_prev": rsi_map.get(t - 900),          # 3 bars back
            "macd_hist": macd_map.get(t),
            "roc": roc_map.get(t),
            "adx": adx,
            "adx_prev": adx_map.get(t - 900),
            "body": abs(c - b["open"]),
            "rng": rng,
            "close_pos": (c - b["low"]) if cp == "CE" else (b["high"] - c),
            "vol": b.get("volume") or 0.0,
            "vol_sma": vol_sma_map.get(t),
            "prev_close": prev_close,
            "day_open": day_open,
        }
        score, aligned, buckets = confluence_score(cp, comps)
        if aligned < MIN_BUCKETS:
            continue
        if score < MIN_SCORE:
            continue

        minute = (t - target_start) // 60
        atm_strike = int(round(c / 50.0) * 50)
        if cp == "CE":
            sl_lvl = or_high * (1.0 - SL_BUF_PCT)
            sl_op = "<"
        else:
            sl_lvl = or_low * (1.0 + SL_BUF_PCT)
            sl_op = ">"

        atr_entry = atr_map.get(t)
        exit_t, exit_reason = _find_exit(t, cp, sl_lvl, c, atr_entry, session_bars, st_map, rsi_map)

        if exit_t is not None:
            ex_min = min((exit_t - target_start) // 60, 15 * 60 + 15)
            hold_m = max(5, ex_min - minute)
            sell_line = f"SELL : NIFTY {atm_strike} {cp} (Hold {hold_m}m · {exit_reason})"
        elif session_ended:
            ex_min = min((session_bars[-1]["time"] - target_start) // 60, 15 * 60 + 15)
            hold_m = max(5, ex_min - minute)
            sell_line = f"SELL : NIFTY {atm_strike} {cp} (Hold {hold_m}m · Session close)"
        else:
            tgt_min = min(minute + 45, 15 * 60 + 15)
            hold_m = max(5, tgt_min - minute)
            sell_line = f"SELL : NIFTY {atm_strike} {cp} (Hold {hold_m}m · SL Index {sl_op} {sl_lvl:.2f})"

        text = f"BUY : NIFTY {atm_strike} {cp} · {minute // 60:02d}:{minute % 60:02d} IST\n{sell_line}"
        signals.append({
            "day": target_day_str,
            "bar_ts": t,
            "strike": atm_strike,
            "cp": cp,
            "entry_spot": round(c, 2),
            "sl_level": round(sl_lvl, 2),
            "score": score,
            "adx": round(adx, 2),
            "rsi": round(rsi, 2),
            "buckets": buckets,
            "aligned_buckets": aligned,
            "suggested_lots": suggest_lots(c, sl_lvl),
            "text": text,
        })
        last_side_ts[cp] = t
        side_count[cp] += 1

    return (target_day_str, signals)


def check_trade_exit(candle_data, trade, cutoff_ts):
    """Live exit check for one tracked trade against the latest CLOSED bars.

    `trade`: dict with bar_ts, cp, sl_level, entry_spot (sl_level may have been
    moved by trailing). Returns (exited: bool, reason: str, price: float).
    """
    if not candle_data or not candle_data.get("candles"):
        return (False, "", 0.0)
    candles = candle_data["candles"]
    inds = candle_data.get("indicators") or {}
    st_map = {p["time"]: p["value"] for p in inds.get("SUPERTREND", [])}
    rsi_map = {p["time"]: p["value"] for p in inds.get("RSI", [])}
    atr_map = {p["time"]: p["value"] for p in inds.get("ATR", [])}

    cp = str(trade["cp"])
    sl = float(trade["sl_level"])
    entry = float(trade["entry_spot"])
    entry_t = int(trade["bar_ts"])
    atr_entry = atr_map.get(entry_t)

    bars = [b for b in candles if b["time"] > entry_t and b["time"] + 300 <= cutoff_ts]
    if not bars:
        return (False, "", 0.0)

    exit_t, reason = _find_exit(entry_t, cp, sl, entry, atr_entry, bars, st_map, rsi_map)
    if exit_t is not None:
        price = next(b["close"] for b in bars if b["time"] == exit_t)
        return (True, reason, float(price))

    # Session over with no hit -> close at the last completed bar.
    last = bars[-1]["time"]
    trade_midnight = (entry_t // 86400) * 86400
    last_midnight = (last // 86400) * 86400
    if last_midnight > trade_midnight or last >= trade_midnight + 54900:
        return (True, f"Session close @ {bars[-1]['close']:.2f}", float(bars[-1]["close"]))
    return (False, "", 0.0)


def trail_stage(entry, orig_sl, cur_sl, price, cp, stage):
    """Trailing logic for a live trade.

    stage 0 -> 1: move reaches 1.0 x original risk  -> SL to entry (cost)
    stage 1 -> 2: move reaches 1.5 x original risk  -> lock 0.5 R profit
    Returns (new_stage, new_sl) — new_sl unchanged when no transition.
    """
    risk = abs(entry - orig_sl)
    if risk <= 0 or stage >= 2:
        return (stage, cur_sl)
    move = (price - entry) if cp == "CE" else (entry - price)
    if stage == 0 and move >= 1.0 * risk:
        return (1, round(entry, 2))
    if stage == 1 and move >= 1.5 * risk:
        lock = 0.5 * risk
        new_sl = entry + lock if cp == "CE" else entry - lock
        return (2, round(new_sl, 2))
    return (stage, cur_sl)
