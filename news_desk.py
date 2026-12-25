"""SignalSutra — Nifty-impact news wire.

Turns a generic market RSS feed into "the 3 headlines most likely to move NIFTY
right now". Every headline is scored on how directly it hits the index, its
direction bias, and how fresh it is, then the top 3 are picked.

Design rules
  * Index drivers outrank single-stock stories (an RBI decision beats one IT name).
  * A direction is only claimed when the headline actually implies one; otherwise
    the item is tagged UNCLEAR rather than guessed.
  * Nothing is ever invented: every field comes from the feed headline text.
  * Only runs on market days, at most once per NEWS_INTERVAL_SEC (default 3 h).
"""
from __future__ import annotations

import hashlib
import logging
import re

log = logging.getLogger("signalsutra.news")

# ── how much a topic is known to move NIFTY (0-10) ───────────────────────────
IMPACT = [
    # (weight, label, pattern)
    (10, "RBI policy",       r"\b(?:rbi|reserve bank)(?:\W+\w+){0,4}?\b(?:policy|repo|rate|mpc|governor|crr|hike|cut|hold)\b"
                             r"|\b(?:repo rate|mpc|monetary policy)\b"),
    (10, "US Fed",           r"\b(?:federal reserve|the fed|fomc|powell|jerome powell)\b"
                             r"|\bfed\s+(?:rate|rates|cut|cuts|hike|hikes|hold|holds|policy|meeting|minutes)\b"),
    (9,  "Inflation",        r"\b(?:cpi|wpi|inflation|consumer price|wholesale price)\b"),
    (9,  "FII / DII flows",  r"\b(?:fii|fiis|fpi|fpis|dii|diis)\b"
                             r"|\b(?:foreign investors?|institutional investors?)\b"
                             r"|\b(?:block deal|bulk deal)\b"),
    (8,  "GDP / growth",     r"\b(?:gdp|iip|industrial production|economic growth|growth forecast)\b"),
    (8,  "Crude oil",        r"\b(?:crude|brent|opec|oil prices?|wti)\b"),
    (8,  "Rupee",            r"\b(?:rupee|inr|dollar index|dxy)\b"),
    (8,  "Tariffs / trade",  r"\b(?:tariff|tariffs|trade deal|trade war|export ban|import duty|customs duty)\b"),
    (7,  "Geopolitics",      r"\b(?:war|ceasefire|sanctions?|conflict|strikes?|attack|border|military)\b"),
    (7,  "US markets",       r"\b(?:wall street|nasdaq|s&p|dow|us stocks|us markets)\b"),
    (7,  "China / global",   r"\b(?:china|beijing|stimulus|yuan|global markets)\b"),
    (7,  "Budget / policy",  r"\b(?:union budget|budget|fiscal deficit|government spending|sebi)\b"),
    (6,  "Index heavyweights", r"\b(?:reliance|hdfc bank|hdfcbank|infosys|infy|tcs|icici bank|sbi|"
                               r"bharti airtel|axis bank|kotak|l&t|larsen|itc|bajaj finance)\b"),
    (6,  "Earnings season",  r"\b(?:q1|q2|q3|q4|quarterly results?|earnings|profit|revenue)\b"),
    (6,  "Regulator",       r"\b(?:rbi|sebi|reserve bank of india|market regulator)\b"),
    (5,  "Market structure", r"\b(?:nifty|sensex|nse|bse|expiry|f&o|derivatives|ipo|circuit)\b"),
]

_IMPACT_RE = [(w, label, re.compile(pat, re.I)) for w, label, pat in IMPACT]

# words that flip the meaning of a headline
_BULL = re.compile(r"\b(?:surge|surges|rally|rallies|gain|gains|rise|rises|jump|jumps|soar|soars|"
                   r"record high|hits high|upgrade|beat|beats|optimism|hope|hopes|recover|rebounds?|"
                   r"strong|boom|boost|stimulus|cut rates?|rate cut|ceasefire|deal|eases|easing)\b", re.I)
_BEAR = re.compile(r"\b(?:fall|falls|slump|slumps|plunge|plunges|crash|crashes|drop|drops|decline|"
                   r"declines|tumble|tumbles|slide|slides|selloff|sell-off|downgrade|miss|misses|"
                   r"fear|fears|worry|worries|weak|recession|hike rates?|rate hike|war|attack|"
                   r"sanctions?|tariffs?|default|ban|bans|outflow|outflows)\b", re.I)

# sector-specific shots that rarely move the whole index on their own
_NARROW = re.compile(r"\b(?:shares? of|stock of|scrip|ipo|listing|bonus|split|dividend|"
                     r"promoter|stake sale|block deal)\b", re.I)


_FALL = re.compile(r"\b(?:fall|falls|fell|drop|drops|slump|slumps|plunge|plunges|slide|slides|"
                   r"ease|eases|easing|decline|declines|tumble|tumbles|down|lower|soften|softens)\b", re.I)
_RISE = re.compile(r"\b(?:rise|rises|rose|surge|surges|jump|jumps|spike|spikes|soar|soars|rally|"
                   r"rallies|gain|gains|climb|climbs|up|higher|firm|firms|record high)\b", re.I)
_FII_BUY = re.compile(r"\b(?:buy|buys|buying|bought|net buyers?|inflow|inflows|pump|pumped)\b", re.I)
_FII_SELL = re.compile(r"\b(?:sell|sells|selling|sold|net sellers?|offload|offloads|dump|dumps|"
                       r"outflow|outflows|pull out|pulled out)\b", re.I)


def _direction(title, label=""):
    """Nifty-oriented bias: (POSITIVE | NEGATIVE | UNCLEAR, strength).

    Some topics read backwards for an importer economy, so they get explicit
    handling instead of the generic up/down word count:
      * crude falling  -> good for India (import bill), rising -> bad
      * rupee falling  -> bad (imported inflation), rising -> good
      * FII buying / net buyers -> good, selling / offloading -> bad
    """
    if label == "Crude oil":
        down, up = len(_FALL.findall(title)), len(_RISE.findall(title))
        if down > up:
            return "POSITIVE", min(down - up, 3)
        if up > down:
            return "NEGATIVE", min(up - down, 3)
        return "UNCLEAR", 0
    if label == "Rupee":
        weak = re.compile(r"\b(?:weak|weaker|record low|slips|slides|falls|fall|depreciat\w*|"
                          r"hits low|all-time low|pressure)\b", re.I)
        strong = re.compile(r"\b(?:strong|stronger|strengthen\w*|gains?|rises?|appreciat\w*|"
                            r"recovers?|firms?)\b", re.I)
        w, st = len(weak.findall(title)), len(strong.findall(title))
        if w > st:
            return "NEGATIVE", min(w - st, 3)
        if st > w:
            return "POSITIVE", min(st - w, 3)
        return "UNCLEAR", 0
    if label == "FII / DII flows":
        b, sl = len(_FII_BUY.findall(title)), len(_FII_SELL.findall(title))
        if b > sl:
            return "POSITIVE", min(b - sl, 3)
        if sl > b:
            return "NEGATIVE", min(sl - b, 3)
        return "UNCLEAR", 0

    up = len(_BULL.findall(title))
    down = len(_BEAR.findall(title))
    if up > down:
        return "POSITIVE", min(up - down, 3)
    if down > up:
        return "NEGATIVE", min(down - up, 3)
    return "UNCLEAR", 0


def score_item(item):
    """Attach impact/score/label to one feed item. Pure function, no network."""
    title = str(item.get("title") or "")
    weight, label = 0, "General market"
    for w, lab, rx in _IMPACT_RE:
        if rx.search(title):
            if w > weight:
                weight, label = w, lab
    if weight == 0:
        weight, label = 3, "General market"
    if _NARROW.search(title) and weight < 7:
        weight = max(0, weight - 2)          # single-stock noise ranks lower

    bias, strength = _direction(title, label)
    # a named index driver with a clear direction is the most tradeable thing there is
    score = weight * 10 + strength * 5
    if bias == "UNCLEAR":
        score -= 5
    if "nifty" in title.lower() or "sensex" in title.lower():
        score += 8
    return {**item, "impact_label": label, "impact_weight": weight,
            "bias": bias, "bias_strength": strength, "score": score}


def rank(items, limit=3):
    """Score, dedupe and return the top `limit` headlines (highest impact first)."""
    scored, seen_titles = [], set()
    for it in items or []:
        s = score_item(it)
        title = str(s.get("title") or "").strip()
        if not title:
            continue
        norm = re.sub(r"[^a-z0-9 ]", "", title.lower())[:70]
        if norm in seen_titles:
            continue
        seen_titles.add(norm)
        scored.append(s)
    scored.sort(key=lambda x: (-x["score"], str(x.get("time") or "")), reverse=False)
    return scored[:limit]


def key_of(item):
    """Stable dedupe key so the same story is never sent twice."""
    raw = str(item.get("link") or item.get("title") or "")
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:24]


# ── scheduling ──────────────────────────────────────────────────────────────
NEWS_INTERVAL_SEC = 3 * 3600          # every 3 hours
SESSION_START = 9 * 3600 + 15 * 60    # 09:15 IST
SESSION_END = 15 * 3600 + 30 * 60     # 15:30 IST


def in_wire_window(tsec):
    """True when the wire is allowed to publish: market-day session hours."""
    return SESSION_START <= tsec <= SESSION_END


def due(last_sent_epoch, now_epoch, tsec):
    """True when >= 3 h have passed since the last wire and we're in session."""
    if not in_wire_window(tsec):
        return False
    if not last_sent_epoch:
        return True
    return (now_epoch - float(last_sent_epoch)) >= NEWS_INTERVAL_SEC


def badge(bias):
    return {"POSITIVE": "🟢 Bullish tilt", "NEGATIVE": "🔴 Bearish tilt"}.get(bias, "⚪ Direction unclear")


def likely_impact(item):
    """One-line, human reading of what the headline implies for Nifty."""
    label = item.get("impact_label") or "General market"
    bias = item.get("bias")
    if bias == "POSITIVE":
        return f"{label} — supportive for Nifty"
    if bias == "NEGATIVE":
        return f"{label} — a headwind for Nifty"
    return f"{label} — watch the Nifty reaction"


def market_day(today_str, candles=None):
    """Weekday check plus (when candles are supplied) a check that today traded."""
    import datetime as _dt
    try:
        d = _dt.date.fromisoformat(today_str)
    except (TypeError, ValueError):
        return False
    if d.weekday() >= 5:
        return False
    if candles:
        last = candles[-1]
        # candle times follow the +19800 "as-if-UTC" convention
        last_day = _dt.datetime.utcfromtimestamp(int(last["time"]) - 19800).strftime("%Y-%m-%d")
        if last_day != today_str:
            return False                      # holiday / feed gap
    return True
