"""SignalSutra — Telegram signal desk with a minimal web admin panel.

Everything subscribers touch happens inside Telegram:
  * onboarding + plan menu (UPI QR / Stars)
  * payment-proof forwarding to the admin DM
  * live signal alerts, Buy-This tracking, exits
  * morning levels, 3-hourly Nifty-impact news wire, EOD report card

Flask app serving three surfaces:
  1. Telegram webhook (/api/telegram/webhook)
  2. admin panel      (/admin, /api/admin/*)
  3. cron entry       (/api/orb-history, /health)

Brand comes exclusively from the BRAND_NAME env var.
"""
import concurrent.futures
import hashlib
import html
import hmac
import json
import logging
import math
import os
import re
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests
from flask import Flask, Response, jsonify, request, send_file, send_from_directory

import news_desk
import report_card
import signal_engine as engine
import tools
import wl_stars_and_payments as payments

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bot")

IST = ZoneInfo("Asia/Kolkata")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

DISCLAIMER = ("<i>Automated indicator analytics for educational/informational use. "
              "Not guaranteed profit, not SEBI-registered investment advice.</i>")

app = Flask(__name__, static_folder=None)

# --------------------------------------------------------------------------- env
def env(name, default=""):
    return (os.getenv(name) or default).strip()


def env_int(name, default):
    try:
        return int(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


TELEGRAM_BOT_TOKEN = env("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = env("TELEGRAM_CHAT_ID")
TELEGRAM_WEBHOOK_SECRET = env("TELEGRAM_WEBHOOK_SECRET")
ADMIN_PANEL_KEY = env("ADMIN_PANEL_KEY")

BRAND_NAME = env("BRAND_NAME", "SignalSutra")
BRAND_TAGLINE = env("BRAND_TAGLINE", "Automated Options Analytics & Signal Desk")

# Two-tier channel funnel (private channels -> pass numeric -100... ids)
FREE_CHANNEL_ID = env("FREE_CHANNEL_ID")
VIP_CHANNEL_ID = env("VIP_CHANNEL_ID")
VIP_INVITE_LINK = env("VIP_INVITE_LINK")
FREE_INVITE_LINK = env("FREE_INVITE_LINK")
WEBSITE_URL = env("WEBSITE_URL", env("RENDER_EXTERNAL_URL")).rstrip("/")

# --------------------------------------------------------------------------- DB
_db_ready = False


def db(sql, params=(), fetch=None):
    """Run one statement. '?' placeholders are translated to psycopg '%s'.
    fetch: 'one' -> tuple|None, 'all' -> list of tuples, None -> write."""
    import psycopg
    url = env("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL not set")
    kwargs = {} if "sslmode" in url else {"sslmode": "require"}
    with psycopg.connect(url, connect_timeout=10, **kwargs) as conn:
        with conn.cursor() as cur:
            cur.execute(sql.replace("?", "%s"), params)
            if fetch == "one":
                return cur.fetchone()
            if fetch == "all":
                return cur.fetchall()
            return None


def db_init():
    """Idempotent schema boot (wl_schema.sql). Safe on every start."""
    global _db_ready
    if _db_ready:
        return True
    path = os.path.join(BASE_DIR, "wl_schema.sql")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            body = fh.read()
        import psycopg
        url = env("DATABASE_URL")
        if not url:
            raise RuntimeError("DATABASE_URL not set")
        kwargs = {} if "sslmode" in url else {"sslmode": "require"}
        with psycopg.connect(url, connect_timeout=10, **kwargs) as conn:
            with conn.cursor() as cur:
                for stmt in body.split(";"):
                    if stmt.strip():
                        cur.execute(stmt)
        _db_ready = True
        log.info("database schema ready")
        return True
    except Exception as exc:
        log.warning("db_init failed (will retry lazily): %s", exc)
        return False


def ensure_db():
    if not _db_ready:
        return db_init()
    return True


# --------------------------------------------------------------------------- telegram
def tg(method, params, timeout=12):
    if not TELEGRAM_BOT_TOKEN:
        log.warning("tg(%s) skipped: TELEGRAM_BOT_TOKEN not set", method)
        return {"ok": False, "error": "no token"}
    try:
        r = requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}",
                          json=params, timeout=timeout)
        data = r.json()
        if not data.get("ok"):
            log.warning("tg(%s) not ok: %s", method, str(data)[:300])
        return data
    except Exception as exc:
        log.warning("tg(%s) failed: %s", method, exc)
        return {"ok": False, "error": str(exc)}


def send_text(chat_id, text, reply_markup=None, disable_preview=True):
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
               "disable_web_page_preview": disable_preview}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    return tg("sendMessage", payload)


def answer_cb(callback_query, text="", show_alert=False):
    tg("answerCallbackQuery", {
        "callback_query_id": callback_query.get("id", ""),
        "text": text, "show_alert": show_alert})


# --------------------------------------------------------------------------- users
def is_admin_chat(chat_id):
    return bool(TELEGRAM_CHAT_ID) and str(chat_id) == TELEGRAM_CHAT_ID


def get_user(chat_id):
    return db("SELECT chat_id, username, first_name, status, paid_until, free_used, first_seen, last_seen "
              "FROM bot_users WHERE chat_id=?", (str(chat_id),), fetch="one")


def effective_status(user):
    if not user:
        return "unknown"
    _, _, _, status, paid_until, free_used, _, _ = user
    if status == "banned":
        return "banned"
    if status == "approved":
        return "approved" if (paid_until or 0) > time.time() else "expired"
    if status == "trial":
        return "trial" if not free_used else "pending"
    if status == "expired":
        return "expired"
    return "pending"


def upsert_user(msg):
    """Insert/update from an incoming message. Returns (user_row, is_brand_new)."""
    frm = msg.get("from") or {}
    chat = msg.get("chat") or {}
    cid = str(chat.get("id") or frm.get("id") or "")
    if not cid:
        return (None, False)
    now = time.time()
    row = get_user(cid)
    username = str(frm.get("username") or "")
    first_name = str(frm.get("first_name") or "")
    if row is None:
        db("INSERT INTO bot_users (chat_id, username, first_name, status, paid_until, free_used, first_seen, last_seen) "
           "VALUES (?, ?, ?, 'pending', 0, 0, ?, ?)",
           (cid, username, first_name, now, now))
        return (get_user(cid), True)
    db("UPDATE bot_users SET username=?, first_name=?, last_seen=? WHERE chat_id=?",
       (username, first_name, now, cid))
    if row[3] == "approved" and (row[4] or 0) < now:
        db("UPDATE bot_users SET status='expired' WHERE chat_id=? AND status='approved'", (cid,))
        row = get_user(cid)
    return (row, False)


def log_manual_payment(chat_id, days, ref):
    """Ledger row for a manually approved (direct UPI QR) payment.

    Amount is parsed from the WEEKLY_PRICE / MONTHLY_PRICE labels
    (e.g. "₹799 / 7 days" -> 799). Failures never block the approval itself.
    """
    try:
        label = os.getenv("WEEKLY_PRICE" if int(days) <= 7 else "MONTHLY_PRICE", "") or ""
        digits = re.sub(r"\D", "", label.split("/")[0])
        amount = float(digits) if digits else 0.0
        db("INSERT INTO payments (chat_id, provider, plan_days, currency, amount, provider_ref, created_at) "
           "VALUES (?, 'upi_manual', ?, 'INR', ?, ?, ?)",
           (str(chat_id), int(days), amount, ref, time.time()))
        log.info("manual payment logged: chat=%s days=%s amount=%s ref=%s", chat_id, days, amount, ref)
    except Exception:
        log.warning("manual payment ledger insert failed for %s", chat_id, exc_info=True)


def notify_admin_new_user(chat_id, display, username):
    uname = f" (@{username})" if username else ""
    buttons = [
        [{"text": "1 Free Signal", "callback_data": f"adm:trial:{chat_id}:0"},
         {"text": "Ban", "callback_data": f"adm:ban:{chat_id}:0"}],
        [{"text": "7 Days", "callback_data": f"adm:approve:{chat_id}:7"},
         {"text": "30 Days", "callback_data": f"adm:approve:{chat_id}:30"}],
    ]
    send_text(TELEGRAM_CHAT_ID,
              f"👤 <b>New user</b>\n{html.escape(display)}{html.escape(uname)}\n"
              f"Chat ID: <code>{html.escape(str(chat_id))}</code>",
              reply_markup={"inline_keyboard": buttons})


# --------------------------------------------------------------------------- signal alerts
# --------------------------------------------------------------------------- channels
def channel_post(channel_id, text=None, photo=None, caption=None, reply_markup=None):
    """Post to a Telegram channel. Returns True on success (silently no-ops if unset)."""
    if not channel_id:
        return False
    if photo:
        res = tg("sendPhoto", {"chat_id": channel_id, "photo": photo,
                               "caption": caption or "", "parse_mode": "HTML",
                               **({"reply_markup": reply_markup} if reply_markup else {})},
                 timeout=45)
    else:
        res = tg("sendMessage", {"chat_id": channel_id, "text": text or "",
                                 "parse_mode": "HTML", "disable_web_page_preview": True,
                                 **({"reply_markup": reply_markup} if reply_markup else {})})
    ok = isinstance(res, dict) and res.get("ok")
    if not ok:
        log.warning("channel post failed (%s): %s", channel_id, str(res)[:300])
    return bool(ok)


def channel_once(day, channel, kind, ref=""):
    """Claim a (day, channel, kind, ref) slot. False if already posted."""
    key_channel = "VIP" if channel == VIP_CHANNEL_ID else ("FREE" if channel == FREE_CHANNEL_ID else channel)
    try:
        row = db("SELECT 1 FROM channel_posts WHERE day=? AND channel=? AND kind=? AND ref=?",
                 (day, key_channel, kind, ref or ""), fetch="one")
        if row:
            return False
        db("INSERT INTO channel_posts (day, channel, kind, ref, sent_at) VALUES (?, ?, ?, ?, ?) "
           "ON CONFLICT (day, channel, kind, ref) DO NOTHING",
           (day, key_channel, kind, ref or "", time.time()))
        return True
    except Exception:
        log.warning("channel_once failed; allowing post", exc_info=True)
        return True


def deliver_vip_access(chat_id, days, paid_until):
    """Approval message: subscription window + VIP channel invite."""
    until = datetime.fromtimestamp(paid_until, IST).strftime("%d %b %Y")
    lines = [f"🎉 <b>Welcome to {html.escape(BRAND_NAME)} VIP</b>",
             f"Subscription active for <b>{days} days</b> — valid till <b>{until}</b>.",
             ""]
    if VIP_INVITE_LINK:
        lines += [f"📈 <b>Join the VIP channel:</b> {html.escape(VIP_INVITE_LINK)}", ""]
    lines += ["Live setups arrive here automatically during market hours.",
              "Commands: /market /levels /news /status /myplan"]
    send_text(chat_id, "\n".join(lines))
    return None


def signal_alert_parts(sig):
    """HTML text + Buy This keyboard per the handoff spec."""
    lots, max_risk, lot_size = sig["suggested_lots"]
    text = (
        f"🚨 <b>Signal Alert</b> ({sig['day']})\n"
        f"<pre>{html.escape(sig['text'])}</pre>\n"
        f"Signal Score: <b>{sig['score']}/100</b>\n"
        f"Suggested Lots: <b>{lots} lot{'s' if lots != 1 else ''}</b> "
        f"(est. max risk ₹{max_risk:,} · qty {lots * lot_size})\n"
        f"SL Reference: Nifty {sig['sl_level']:.2f}\n"
        f"{DISCLAIMER}"
    )
    markup = {"inline_keyboard": [[{
        "text": "✅ Buy This (Track Exit)",
        "callback_data": f"buy:{sig['day']}:{sig['bar_ts']}:{sig['strike']}:{sig['cp']}"}]]}
    return text, markup


def send_signal_alert(chat_id, sig):
    text, markup = signal_alert_parts(sig)
    res = send_text(chat_id, text, reply_markup=markup)
    message_id = (res.get("result") or {}).get("message_id")
    if message_id:
        db("INSERT INTO orb_messages (day, bar_ts, chat_id, message_id, sent_at, expired) "
           "VALUES (?, ?, ?, ?, ?, 0) "
           "ON CONFLICT (day, bar_ts, chat_id) DO UPDATE SET message_id=EXCLUDED.message_id, "
           "sent_at=EXCLUDED.sent_at, expired=0",
           (sig["day"], sig["bar_ts"], str(chat_id), message_id, time.time()))
    return message_id


def clear_keyboard(day, bar_ts, chat_id, label="⏹ Closed"):
    row = db("SELECT message_id FROM orb_messages WHERE day=? AND bar_ts=? AND chat_id=?",
             (day, bar_ts, str(chat_id)), fetch="one")
    if not row:
        return
    tg("editMessageReplyMarkup", {
        "chat_id": str(chat_id), "message_id": int(row[0]),
        "reply_markup": {"inline_keyboard": [[{"text": label, "callback_data": "noop"}]]}})
    db("UPDATE orb_messages SET expired=1 WHERE day=? AND bar_ts=? AND chat_id=?",
       (day, bar_ts, str(chat_id)))


def deliver_signal(sig):
    """Persist + distribute one engine signal to approved users and eligible trials."""
    db("INSERT INTO orb_signals (day, bar_ts, strike, cp, entry_spot, sl_level, score, text) "
       "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (day, bar_ts) DO NOTHING",
       (sig["day"], sig["bar_ts"], sig["strike"], sig["cp"], sig["entry_spot"],
        sig["sl_level"], sig["score"], sig["text"]))
    already = db("SELECT 1 FROM orb_notified WHERE day=? AND bar_ts=?",
                 (sig["day"], sig["bar_ts"]), fetch="one")
    if already:
        return 0
    delivered = 0
    approved = db("SELECT chat_id FROM bot_users WHERE status='approved' AND paid_until > ?",
                  (time.time(),), fetch="all") or []
    for (cid,) in approved:
        if send_signal_alert(cid, sig):
            delivered += 1
    trial_min = payments.trial_min_score()
    if sig["score"] >= trial_min:
        trials = db("SELECT chat_id FROM bot_users WHERE status='trial' AND free_used=0", fetch="all") or []
        for (cid,) in trials:
            if not send_signal_alert(cid, sig):
                continue
            delivered += 1
            db("UPDATE bot_users SET free_used=1, status='pending', last_seen=? "
               "WHERE chat_id=? AND status='trial'", (time.time(), cid))
            payments.send_plan_menu(tg, cid, ustatus="trial_done")
    if VIP_CHANNEL_ID:
        text, markup = signal_alert_parts(sig)
        if channel_once(sig["day"], VIP_CHANNEL_ID, "signal", str(sig["bar_ts"])):
            channel_post(VIP_CHANNEL_ID, text=text, reply_markup=markup)
    db("INSERT INTO orb_notified (day, bar_ts, sent_at) VALUES (?, ?, ?) "
       "ON CONFLICT (day, bar_ts) DO NOTHING",
       (sig["day"], sig["bar_ts"], time.time()))
    return delivered


# --------------------------------------------------------------------------- late-entry check
def _ind(inds, name, key, t):
    src = inds.get(name)
    if isinstance(src, dict):
        src = src.get(key) or []
    for p in src or []:
        if p["time"] == t:
            return p["value"]
    return None


def late_entry_verdict(candle_data, cp, sl_level):
    """GOOD ENTRY / CAUTION / HIGH RISK vs SL, SuperTrend, EMA9, RSI9 on the latest closed bar."""
    if not candle_data or not candle_data.get("candles"):
        return "CAUTION"
    cutoff = int(time.time()) + 19800
    closed = [b for b in candle_data["candles"] if b["time"] + 300 <= cutoff]
    if not closed:
        return "CAUTION"
    last = closed[-1]
    t, spot = last["time"], last["close"]
    inds = candle_data.get("indicators") or {}
    st = _ind(inds, "SUPERTREND", None, t)
    ema9 = _ind(inds, "EMA", None, t)
    rsi = _ind(inds, "RSI", None, t)
    if cp == "CE":
        if spot <= sl_level:
            return "HIGH RISK"
        checks = []
        if st is not None:
            checks.append(spot > st)
        if ema9 is not None:
            checks.append(spot > ema9)
        if rsi is not None:
            checks.append(50 <= rsi <= 75)
    else:
        if spot >= sl_level:
            return "HIGH RISK"
        checks = []
        if st is not None:
            checks.append(spot < st)
        if ema9 is not None:
            checks.append(spot < ema9)
        if rsi is not None:
            checks.append(25 <= rsi <= 50)
    known = [c for c in checks if c is not None]
    if not known:
        return "CAUTION"
    hits = sum(1 for c in known if c)
    if hits == len(known) and len(known) >= 2:
        return "GOOD ENTRY"
    if hits >= max(1, len(known) // 2):
        return "CAUTION"
    return "HIGH RISK"


# --------------------------------------------------------------------------- tracked trades
def monitor_tracked(candle_data, cutoff_ts):
    """Evaluate active tracked trades: exits, trailing SL updates, alert cleanup."""
    out = {"exits": 0, "trail_updates": 0}
    if not candle_data:
        return out
    rows = db("SELECT id, day, bar_ts, chat_id, strike, cp, sl_level, entry_spot, status, trail_stage "
              "FROM tracked_trades WHERE status IN ('active','alerted')", fetch="all") or []
    if not rows:
        return out
    for (tid, day, bar_ts, cid, strike, cp, sl_level, entry_spot, status, stage) in rows:
        trade = {"bar_ts": bar_ts, "cp": cp, "sl_level": sl_level, "entry_spot": entry_spot}
        try:
            exited, reason, price = engine.check_trade_exit(candle_data, trade, cutoff_ts)
        except Exception:
            log.exception("exit check failed for %s", tid)
            continue
        if exited:
            send_text(cid,
                      f"🔔 <b>Position Exit</b>\n"
                      f"NIFTY {strike} {cp} — {html.escape(reason)}\n"
                      f"<i>Tracked signal closed automatically.</i>")
            db("UPDATE tracked_trades SET status='closed' WHERE id=?", (tid,))
            clear_keyboard(day, bar_ts, cid, "✅ Position closed")
            out["exits"] += 1
            continue
        # Trailing SL (original risk measured against the signal's SL, not the moved one)
        sig = db("SELECT sl_level FROM orb_signals WHERE day=? AND bar_ts=?", (day, bar_ts), fetch="one")
        if not sig:
            continue
        last_closed = [b for b in candle_data["candles"] if b["time"] + 300 <= cutoff_ts]
        if not last_closed:
            continue
        price = last_closed[-1]["close"]
        new_stage, new_sl = engine.trail_stage(entry_spot, sig[0], sl_level, price, cp, int(stage or 0))
        if new_stage != int(stage or 0):
            db("UPDATE tracked_trades SET trail_stage=?, sl_level=?, status='alerted' WHERE id=?",
               (new_stage, new_sl, tid))
            label = ("SL moved to entry (cost)" if new_stage == 1
                     else f"Profit lock: SL → {new_sl:.2f}")
            send_text(cid,
                      f"📈 <b>Trade Update</b>\nNIFTY {strike} {cp} — {label}\n"
                      f"<i>Automatic trail. Exit alert follows if price reverses.</i>")
            out["trail_updates"] += 1
    return out


# --------------------------------------------------------------------------- push messages
def push_morning(day, tsec):
    if not (9 * 3600 + 15 * 60 <= tsec < 9 * 3600 + 45 * 60):
        return 0
    if db("SELECT 1 FROM morning_sent WHERE day=?", (day,), fetch="one"):
        return 0
    users = db("SELECT chat_id FROM bot_users WHERE status='approved' AND paid_until > ?",
               (time.time(),), fetch="all") or []
    # free-channel lead magnet: snapshot + reference levels every morning
    if FREE_CHANNEL_ID and channel_once(day, FREE_CHANNEL_ID, "morning"):
        channel_post(FREE_CHANNEL_ID, text=build_morning_post(day, vip=False))
    if VIP_CHANNEL_ID and channel_once(day, VIP_CHANNEL_ID, "morning"):
        channel_post(VIP_CHANNEL_ID, text=build_morning_post(day, vip=True))
    for (cid,) in users:
        send_text(cid,
                  f"☀️ <b>Market Open — {day}</b>\n"
                  f"Nifty 15-min Opening Range forms 09:15–09:30 IST. "
                  f"Buffered breakout alerts begin after 09:30.\n"
                  f"Commands: /market /levels /news /status")
    if users:
        db("INSERT INTO morning_sent (day, sent_at) VALUES (?, ?) ON CONFLICT (day) DO NOTHING",
           (day, time.time()))
        return len(users)
    # ensure the row exists even with zero users so we don't re-attempt every ping
    db("INSERT INTO morning_sent (day, sent_at) VALUES (?, ?) ON CONFLICT (day) DO NOTHING",
       (day, time.time()))
    return 0


def build_morning_post(day, vip=False):
    """Pre-market snapshot for the channels (free = teaser levels, vip = full)."""
    lines = [f"☀️ <b>{html.escape(BRAND_NAME)} — Pre-Market {day}</b>", ""]
    try:
        data = tools.get_candles("^NSEI", "5d", "5m", [("EMA", 21), ("VWAP", 1), ("ATR", 14), ("RSI", 9)])
        candles = (data or {}).get("candles") or []
        last = candles[-1] if candles else None
        if last:
            lines.append(f"<b>Nifty prev close:</b> {last['close']:,.2f}")
            hi = max(b["high"] for b in candles[-15:])
            lo = min(b["low"] for b in candles[-15:])
            lines.append(f"<b>Near-term range:</b> {lo:,.1f} — {hi:,.1f}")
    except Exception:
        log.warning("morning snapshot feed failed", exc_info=True)
    lines += ["",
              "⏱ Opening Range: <b>09:15–09:30 IST</b>",
              "🔓 Buffered breakouts evaluated after 09:30.",
              ""]
    if vip:
        lines += ["<i>VIP: every qualifying setup lands here with entry, SL, strike and score.</i>"]
    else:
        lines += ["<i>Live setups are posted in the VIP channel. Upgrade to unlock.</i>"]
        if VIP_INVITE_LINK:
            lines += [f"➡️ {html.escape(VIP_INVITE_LINK)}"]
    lines.append(DISCLAIMER)
    return "\n".join(lines)


def day_report(day):
    """Build card-ready signals + stats for one session day from the logged ledger."""
    rows = db("SELECT bar_ts, strike, cp, entry_spot, sl_level, score FROM orb_signals "
              "WHERE day=? ORDER BY bar_ts", (day,), fetch="all") or []
    candle_data = None
    try:
        candle_data = tools.get_candles("^NSEI", "5d", "5m", engine.INDICATOR_REQUESTS)
    except Exception:
        log.warning("day_report feed failed", exc_info=True)

    sigs, wins, losses, scores = [], 0, 0, []
    for bar_ts, strike, cp, entry_spot, sl_level, score in rows:
        result = "OPEN"
        if candle_data:
            ex, reason, _price = engine.check_trade_exit(
                candle_data, {"bar_ts": int(bar_ts), "cp": cp, "sl_level": sl_level,
                              "entry_spot": entry_spot}, int(time.time()) + 19800)
            if ex:
                if "SL Index" in reason:
                    result = "LOSS"
                    losses += 1
                else:
                    result = "WIN"
                    wins += 1
        scores.append(int(score))
        sigs.append({"cp": cp, "strike": int(strike), "entry_spot": float(entry_spot),
                     "sl_level": float(sl_level), "score": int(score),
                     "time": datetime.fromtimestamp(int(bar_ts) - 19800, IST).strftime("%H:%M IST"),
                     "result": result})

    stats = {"total": len(rows), "wins": wins, "losses": losses,
             "best_score": max(scores) if scores else 0,
             "avg_score": round(sum(scores) / len(scores)) if scores else 0}
    try:
        q = tools.get_candles("^NSEI", "5d", "5m", [("ATR", 14)])
        cs = (q or {}).get("candles") or []
        if cs:
            stats["nifty_close"] = cs[-1]["close"]
            prev = [c for c in cs if (c["time"] - 19800) // 86400 != (cs[-1]["time"] - 19800) // 86400]
            if prev:
                stats["nifty_chg"] = round(100.0 * (cs[-1]["close"] - prev[-1]["close"]) / prev[-1]["close"], 2)
    except Exception:
        pass
    return sigs, stats


def push_eod(day, tsec):
    if tsec < 15 * 3600 + 15 * 60:
        return 0
    if db("SELECT 1 FROM eod_sent WHERE day=?", (day,), fetch="one"):
        return 0
    sigs, stats = day_report(day)
    n = stats["total"]

    # report cards: full -> VIP, redacted teaser -> free channel
    full_png = teaser_png = None
    try:
        full_png = report_card.render(day, sigs, stats, brand=BRAND_NAME,
                                      variant="full", tagline=BRAND_TAGLINE)
        teaser_png = report_card.render(day, sigs, stats, brand=BRAND_NAME,
                                        variant="teaser", tagline=BRAND_TAGLINE)
    except Exception:
        log.exception("report card render failed")

    if VIP_CHANNEL_ID and channel_once(day, VIP_CHANNEL_ID, "eod"):
        if full_png:
            channel_post(VIP_CHANNEL_ID, photo=full_png,
                         caption=f"📊 <b>EOD Report — {day}</b>\n{n} logged setup(s). Details above.")
        else:
            channel_post(VIP_CHANNEL_ID, text=f"📊 <b>EOD Report — {day}</b>\n{n} logged setup(s).")
    if FREE_CHANNEL_ID and channel_once(day, FREE_CHANNEL_ID, "eod"):
        if teaser_png:
            channel_post(FREE_CHANNEL_ID, photo=teaser_png,
                         caption=f"📊 <b>Today's desk recap — {day}</b>\n"
                                 f"{n} setup(s) logged. Strikes are VIP-only.\n"
                                 f"<i>Full card lands in the VIP channel.</i>")
        else:
            channel_post(FREE_CHANNEL_ID, text=f"📊 Today's recap — {n} setup(s) logged.")

    users = db("SELECT chat_id FROM bot_users WHERE status='approved' AND paid_until > ?",
               (time.time(),), fetch="all") or []
    for (cid,) in users:
        if full_png:
            tg("sendPhoto", {"chat_id": cid, "photo": full_png,
                             "caption": f"📊 <b>EOD Summary — {day}</b>\n{n} signal(s) fired.",
                             "parse_mode": "HTML"}, timeout=45)
        else:
            send_text(cid, f"📅 <b>EOD Summary — {day}</b>\n{n} signal(s) fired today.\n{DISCLAIMER}")
    db("INSERT INTO eod_sent (day, sent_at) VALUES (?, ?) ON CONFLICT (day) DO NOTHING",
       (day, time.time()))
    return len(users)


def push_news(day, tsec):
    """Top 3 Nifty-moving headlines, once every 3 hours on market days.

    Throttle lives in the DB (news_scan) so it survives restarts and Render
    cold starts. Each headline is sent at most once ever (news_notified).
    """
    now = time.time()
    row = db("SELECT attempted FROM news_scan WHERE id=1", fetch="one")
    last_sent = float(row[0]) if row else 0.0
    if not news_desk.due(last_sent, now, tsec):
        return 0

    # market day guard: weekday + at least one bar for today
    candles = None
    try:
        candles = ((tools.get_candles("^NSEI", "5d", "5m", [("ATR", 14)]) or {}).get("candles")) or None
    except Exception:
        log.warning("news: candle check failed", exc_info=True)
    if not news_desk.market_day(day, candles):
        return 0

    try:
        data = tools.get_news()
    except Exception:
        log.warning("news: feed failed", exc_info=True)
        return 0
    items = (data or {}).get("items") or []
    if not items:
        return 0

    fresh = []
    for it in news_desk.rank(items, limit=12):
        key = news_desk.key_of(it)
        if db("SELECT 1 FROM news_notified WHERE key_hash=?", (key,), fetch="one"):
            continue
        fresh.append((key, it))
        if len(fresh) >= 3:
            break
    if not fresh:
        return 0

    lines = [f"📰 <b>Market Wire — 3-hourly Nifty check</b>",
             f"<i>{datetime.fromtimestamp(now, IST).strftime('%H:%M IST')} · "
             f"top {len(fresh)} headline{'s' if len(fresh) > 1 else ''} that can move the index</i>", ""]
    for i, (_, it) in enumerate(fresh, 1):
        title = html.escape(str(it.get("title") or "").strip())
        link = html.escape(str(it.get("link") or ""), quote=True)
        lines.append(f"<b>{i}. <a href=\"{link}\">{title}</a></b>")
        lines.append(f"   {news_desk.badge(it.get('bias'))} · <i>{html.escape(news_desk.likely_impact(it))}</i>")
        lines.append("")
    lines.append("<i>Headline read-through only — not a trade signal.</i>")

    text = "\n".join(lines)
    users = db("SELECT chat_id FROM bot_users WHERE status='approved' AND paid_until > ?",
               (now,), fetch="all") or []
    for (cid,) in users:
        send_text(cid, text)
    slot = str(int(now // 60))          # one channel post per publication minute
    if FREE_CHANNEL_ID and channel_once(day, FREE_CHANNEL_ID, "news", slot):
        channel_post(FREE_CHANNEL_ID, text=text)
    if VIP_CHANNEL_ID and channel_once(day, VIP_CHANNEL_ID, "news", slot):
        channel_post(VIP_CHANNEL_ID, text=text)

    for key, _ in fresh:
        db("INSERT INTO news_notified (key_hash, sent_at) VALUES (?, ?) ON CONFLICT DO NOTHING",
           (key, now))
    db("INSERT INTO news_scan (id, attempted) VALUES (1, ?) "
       "ON CONFLICT (id) DO UPDATE SET attempted=EXCLUDED.attempted", (now,))
    log.info("news wire sent to %s subscribers (%s items)", len(users), len(fresh))
    return len(users)


# --------------------------------------------------------------------------- scan pipeline
def shifted_midnight(day_str):
    """Shifted epoch (epoch as-if-UTC) of IST midnight — matches tools.t() convention."""
    import calendar
    d = datetime.strptime(day_str, "%Y-%m-%d")
    return calendar.timegm((d.year, d.month, d.day, 0, 0, 0))


def scan_orb():
    """One cron tick: throttle -> candles -> engine -> distribute -> track exits -> pushes."""
    ensure_db()
    now = time.time()
    ist = datetime.now(IST)
    day = ist.strftime("%Y-%m-%d")
    tsec = ist.hour * 3600 + ist.minute * 60 + ist.second

    row = db("SELECT attempted FROM orb_scan WHERE day=?", (day,), fetch="one")
    if row and now - float(row[0]) < 45:
        return {"throttled": True, "day": day}
    db("INSERT INTO orb_scan (day, attempted) VALUES (?, ?) "
       "ON CONFLICT (day) DO UPDATE SET attempted=EXCLUDED.attempted", (day, now))

    out = {"day": day, "signals": 0, "delivered": 0, "exits": 0, "trail": 0,
           "morning": 0, "eod": 0, "news": 0}
    weekday = ist.weekday() < 5
    in_session = weekday and 9 * 3600 + 15 * 60 <= tsec <= 15 * 3600 + 30 * 60

    active = db("SELECT id, day, bar_ts, chat_id, strike, cp, sl_level, entry_spot, status, trail_stage "
                "FROM tracked_trades WHERE status IN ('active','alerted')", fetch="all") or []

    candle_data = None
    if (weekday and in_session) or active:
        try:
            candle_data = tools.get_candles("^NSEI", "5d", "5m", engine.INDICATOR_REQUESTS)
        except Exception:
            log.exception("get_candles failed")
            candle_data = None

    if candle_data and weekday and in_session:
        target_start = shifted_midnight(day)
        cutoff = int(now) + 19800
        try:
            resolved, sigs = engine.scan_nifty_signals(candle_data, day, target_start, cutoff, day)
            if resolved == day:
                for sig in sigs:
                    out["signals"] += 1
                    try:
                        out["delivered"] += deliver_signal(sig)
                    except Exception:
                        log.exception("deliver_signal failed for bar %s", sig.get("bar_ts"))
        except Exception:
            log.exception("engine scan failed")

    if candle_data and active:
        try:
            mon = monitor_tracked(candle_data, int(now) + 19800)
            out["exits"] += mon["exits"]
            out["trail"] += mon["trail_updates"]
        except Exception:
            log.exception("monitor_tracked failed")

    if weekday:
        try:
            out["morning"] = push_morning(day, tsec)
            out["news"] = push_news(day, tsec)
            out["eod"] = push_eod(day, tsec)
        except Exception:
            log.exception("push messages failed")

    log.info("scan %s: %s", day, out)
    return out


# --------------------------------------------------------------------------- callbacks
def cb_adm(callback_query, parts):
    cid = str((callback_query.get("from") or {}).get("id") or "")
    if not is_admin_chat(cid):
        answer_cb(callback_query, "⛔ Admin only", show_alert=True)
        return
    if len(parts) < 4:
        answer_cb(callback_query, "Bad payload")
        return
    _, action, target, days_s = parts[0], parts[1], parts[2], parts[3]
    days = int(days_s) if str(days_s).lstrip("-").isdigit() else 7
    now = time.time()
    target = str(target)
    try:
        if action == "trial":
            existing = get_user(target)
            if existing:
                db("UPDATE bot_users SET status='trial', free_used=0 WHERE chat_id=?", (target,))
            else:
                db("INSERT INTO bot_users (chat_id, username, first_name, status, paid_until, free_used, first_seen, last_seen) "
                   "VALUES (?, '', '', 'trial', 0, 0, ?, ?)", (target, now, now))
            answer_cb(callback_query, "✅ 1 free signal armed")
            send_text(TELEGRAM_CHAT_ID, f"✅ Trial armed for <code>{html.escape(target)}</code>")
        elif action == "approve":
            existing = get_user(target)
            if existing:
                base = max(now, existing[4] or 0)
                db("UPDATE bot_users SET status='approved', paid_until=?, free_used=1, last_seen=? WHERE chat_id=?",
                   (base + days * 86400, now, target))
            else:
                db("INSERT INTO bot_users (chat_id, username, first_name, status, paid_until, free_used, first_seen, last_seen) "
                   "VALUES (?, '', '', 'approved', ?, 1, ?, ?)", (target, now + days * 86400, now, now))
            log_manual_payment(target, days, "tg-admin")
            answer_cb(callback_query, f"✅ Approved {days} days")
            send_text(TELEGRAM_CHAT_ID, f"✅ Approved <code>{html.escape(target)}</code> for {days} days")
            try:
                paid_until = (get_user(target) or [None] * 5)[4] or (now + days * 86400)
                deliver_vip_access(target, days, float(paid_until))
            except Exception:
                log.exception("access delivery failed for %s", target)
                send_text(target, f"🎉 <b>Access Approved ({days} days)</b>\nLive signals will arrive automatically.")
        elif action == "ban":
            existing = get_user(target)
            if existing:
                db("UPDATE bot_users SET status='banned' WHERE chat_id=?", (target,))
            else:
                db("INSERT INTO bot_users (chat_id, username, first_name, status, paid_until, free_used, first_seen, last_seen) "
                   "VALUES (?, '', '', 'banned', 0, 0, ?, ?)", (target, now, now))
            answer_cb(callback_query, "🚫 Banned")
            send_text(TELEGRAM_CHAT_ID, f"🚫 Banned <code>{html.escape(target)}</code>")
        else:
            answer_cb(callback_query, "Unknown action")
    except Exception:
        log.exception("adm action failed")
        answer_cb(callback_query, "DB error", show_alert=True)


def cb_plan_stars(callback_query, parts):
    cid = str((callback_query.get("from") or {}).get("id") or "")
    if len(parts) < 3 or parts[2] not in ("7", "30"):
        answer_cb(callback_query, "Bad plan")
        return
    answer_cb(callback_query, "Invoice sent ✅")
    payments.send_stars_invoice(tg, cid, int(parts[2]))


def cb_buy(callback_query, parts):
    cid = str((callback_query.get("from") or {}).get("id") or "")
    if len(parts) != 5:
        answer_cb(callback_query, "Invalid payload")
        return
    _, day, bar_ts_s, strike_s, cp = parts
    try:
        bar_ts, strike = int(bar_ts_s), int(strike_s)
    except ValueError:
        answer_cb(callback_query, "Invalid payload")
        return
    if cp not in ("CE", "PE"):
        answer_cb(callback_query, "Invalid payload")
        return

    # 1-hour auto-expiry on the tap
    msg_row = db("SELECT sent_at FROM orb_messages WHERE day=? AND bar_ts=? AND chat_id=?",
                 (day, bar_ts, cid), fetch="one")
    if msg_row:
        age = time.time() - float(msg_row[0])
    else:
        age = (time.time() + 19800) - bar_ts
    if age > 3600:
        answer_cb(callback_query, "⌛ This signal expired (1h).", show_alert=True)
        clear_keyboard(day, bar_ts, cid, "⌛ Expired")
        return

    tid = f"{day}:{bar_ts}:{cid}"
    existing = db("SELECT status FROM tracked_trades WHERE id=?", (tid,), fetch="one")
    if existing and existing[0] in ("active", "alerted"):
        answer_cb(callback_query, "Already tracking this signal ✓")
        return

    sig = db("SELECT strike, cp, entry_spot, sl_level FROM orb_signals WHERE day=? AND bar_ts=?",
             (day, bar_ts), fetch="one")
    if not sig:
        answer_cb(callback_query, "Signal record not found", show_alert=True)
        return
    sig_strike, sig_cp, entry_spot, sl_level = sig

    try:
        candle_data = tools.get_candles("^NSEI", "5d", "5m", engine.INDICATOR_REQUESTS)
    except Exception:
        candle_data = None
    verdict = late_entry_verdict(candle_data, sig_cp, sl_level)

    now = time.time()
    db("INSERT INTO tracked_trades (id, day, bar_ts, chat_id, strike, cp, sl_level, entry_spot, status, created_at, trail_stage) "
       "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, 0) "
       "ON CONFLICT (id) DO UPDATE SET status='active', sl_level=EXCLUDED.sl_level, "
       "trail_stage=0, created_at=EXCLUDED.created_at",
       (tid, day, bar_ts, cid, sig_strike, sig_cp, sl_level, entry_spot, now))
    answer_cb(callback_query, f"{verdict} — tracking ✓")

    emoji = {"GOOD ENTRY": "🟢", "CAUTION": "🟡", "HIGH RISK": "🔴"}.get(verdict, "⚪")
    send_text(cid,
              f"{emoji} <b>Trade Tracked — {verdict}</b>\n"
              f"NIFTY {sig_strike} {sig_cp} · entry {entry_spot:.2f} · SL {sl_level:.2f}\n"
              f"<i>Late-entry check vs SL / SuperTrend / EMA9 / RSI9. "
              f"You'll get an instant alert on exit or reversal.</i>",
              reply_markup={"inline_keyboard": [[{
                  "text": "✖ Close Position",
                  "callback_data": f"exit:{day}:{bar_ts}"}]]})


def cb_exit(callback_query, parts):
    cid = str((callback_query.get("from") or {}).get("id") or "")
    if len(parts) != 3:
        answer_cb(callback_query, "Invalid payload")
        return
    _, day, bar_ts_s = parts
    tid = f"{day}:{bar_ts_s}:{cid}"
    row = db("SELECT status, strike, cp FROM tracked_trades WHERE id=?", (tid,), fetch="one")
    if not row:
        answer_cb(callback_query, "No tracked trade", show_alert=True)
        return
    if row[0] == "closed":
        answer_cb(callback_query, "Already closed")
        return
    db("UPDATE tracked_trades SET status='closed' WHERE id=?", (tid,))
    answer_cb(callback_query, "Position closed ✓")
    msg = callback_query.get("message") or {}
    msg_id = msg.get("message_id")
    if msg_id:
        tg("editMessageReplyMarkup", {
            "chat_id": cid, "message_id": msg_id,
            "reply_markup": {"inline_keyboard": [[{"text": "✅ Closed by user", "callback_data": "noop"}]]}})
    clear_keyboard(day, int(bar_ts_s) if bar_ts_s.lstrip("-").isdigit() else 0, cid, "✅ Closed by user")
    send_text(cid, f"✅ <b>Position closed</b>\nNIFTY {row[1]} {row[2]} — manual close recorded.")


def cb_payreq(callback_query, parts):
    """Admin approves/rejects a forwarded payment proof."""
    cid = str((callback_query.get("from") or {}).get("id") or "")
    if not is_admin_chat(cid):
        answer_cb(callback_query, "⛔ Admin only", show_alert=True)
        return
    if len(parts) < 3:
        answer_cb(callback_query, "Bad payload")
        return
    action, req_id = parts[1], parts[2]
    try:
        row = db("SELECT chat_id, status FROM payment_requests WHERE id=?", (int(req_id),), fetch="one")
    except Exception:
        answer_cb(callback_query, "DB error", show_alert=True)
        return
    if not row:
        answer_cb(callback_query, "Request not found", show_alert=True)
        return
    target, status = str(row[0]), str(row[1])
    if status != "pending":
        answer_cb(callback_query, f"Already {status}")
        return
    if action == "approve":
        db("UPDATE payment_requests SET status='approved' WHERE id=?", (int(req_id),))
        answer_cb(callback_query, "✅ Approved")
        send_text(TELEGRAM_CHAT_ID,
                  f"✅ Payment proof approved for <code>{html.escape(target)}</code>.\n"
                  f"Now set the plan: /admin panel or use the buttons on the user alert.")
        # default to a 7-day activation so the buyer is never left waiting
        now = time.time()
        existing = get_user(target)
        if existing:
            base = max(now, existing[4] or 0)
            db("UPDATE bot_users SET status='approved', paid_until=?, free_used=1, last_seen=? WHERE chat_id=?",
               (base + 7 * 86400, now, target))
            paid_until = base + 7 * 86400
        else:
            paid_until = now + 7 * 86400
            db("INSERT INTO bot_users (chat_id, username, first_name, status, paid_until, free_used, first_seen, last_seen) "
               "VALUES (?, '', '', 'approved', ?, 1, ?, ?)", (target, paid_until, now, now))
        log_manual_payment(target, 7, f"proof-{req_id}")
        deliver_vip_access(target, 7, paid_until)
    elif action == "reject":
        db("UPDATE payment_requests SET status='rejected' WHERE id=?", (int(req_id),))
        answer_cb(callback_query, "❌ Rejected")
        send_text(target, "❌ <b>Payment could not be verified.</b>\n"
                          "Please re-send the UTR / reference number or contact the admin.")
    else:
        answer_cb(callback_query, "Unknown action")


def forward_payment_proof(msg, cid, text=None):
    """Send a buyer's proof to the admin DM with one-tap Approve / Reject."""
    photo = None
    document = msg.get("document")
    if msg.get("photo"):
        photo = msg["photo"][-1]["file_id"]
    elif document:
        photo = document.get("file_id")
    kind = "photo" if photo else "text"
    body = (text or msg.get("caption") or "").strip()
    try:
        req_id = db("INSERT INTO payment_requests (chat_id, kind, file_id, text, status, created_at) "
                    "VALUES (?, ?, ?, ?, 'pending', ?) RETURNING id",
                    (cid, kind, photo or "", body[:800], time.time()), fetch="one")[0]
    except Exception:
        log.exception("payment request insert failed")
        send_text(cid, "⚠️ Could not log that. Please try again.")
        return
    frm = msg.get("from") or {}
    who = " ".join(x for x in [str(frm.get("first_name") or ""), str(frm.get("last_name") or "")] if x).strip()
    uname = f"@{frm['username']}" if frm.get("username") else "—"
    head = (f"💳 <b>New payment proof #{req_id}</b>\n"
            f"User: {html.escape(who or str(cid))} ({html.escape(uname)})\n"
            f"Chat ID: <code>{html.escape(cid)}</code>\n")
    if body:
        head += f"Ref/UTR: <code>{html.escape(body[:120])}</code>\n"
    head += "\nVerify the credit in your bank app, then approve (activates 7 days by default)."
    kb = {"inline_keyboard": [[
        {"text": "✅ Approve 7d", "callback_data": f"payreq:approve:{req_id}"},
        {"text": "❌ Reject", "callback_data": f"payreq:reject:{req_id}"},
    ], [
        {"text": "⭐ 30 days instead", "callback_data": f"adm:approve:{cid}:30"},
        {"text": "🔑 Re-send key", "callback_data": f"adm:approve:{cid}:7"},
    ]]}
    if TELEGRAM_CHAT_ID:
        if photo:
            tg("sendPhoto", {"chat_id": TELEGRAM_CHAT_ID, "photo": photo,
                             "caption": head, "parse_mode": "HTML", "reply_markup": kb}, timeout=30)
        else:
            send_text(TELEGRAM_CHAT_ID, head, reply_markup=kb)
    send_text(cid, f"✅ Proof received (#{req_id}).\n"
                   f"The admin verifies the credit and activates your plan, usually within minutes.\n"
                   f"Your VIP invite arrives right after approval.")


def handle_callback(callback_query):
    data = str(callback_query.get("data") or "")
    parts = data.split(":")
    head = parts[0]
    try:
        if head == "adm":
            cb_adm(callback_query, parts)
        elif head == "plan":
            cb_plan_stars(callback_query, parts)
        elif head == "buy":
            cb_buy(callback_query, parts)
        elif head == "exit":
            cb_exit(callback_query, parts)
        elif head == "payreq":
            cb_payreq(callback_query, parts)
        else:
            answer_cb(callback_query, "")
    except Exception:
        log.exception("callback failed: %s", data[:80])
        answer_cb(callback_query, "Error", show_alert=True)


# --------------------------------------------------------------------------- commands
def cmd_market(chat_id):
    symbols = [("^NSEI", "Nifty 50"), ("^BSESN", "Sensex"),
               ("^NSEBANK", "Bank Nifty"), ("^INDIAVIX", "India VIX")]
    results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futs = {pool.submit(tools.get_price, sym): name for sym, name in symbols}
        for fut in concurrent.futures.as_completed(futs):
            name = futs[fut]
            try:
                results[name] = fut.result()
            except Exception:
                results[name] = {"error": "unavailable"}
    lines = ["📊 <b>Market Snapshot</b>"]
    for _, name in symbols:
        p = results.get(name) or {}
        if "error" in p:
            lines.append(f"• <b>{name}:</b> unavailable")
        else:
            lines.append(f"• <b>{name}:</b> {p['price']:,} <i>({p['as_of']})</i>")
    lines.append(DISCLAIMER)
    send_text(chat_id, "\n".join(lines))


def cmd_levels(chat_id):
    try:
        data = tools.get_candles("^NSEI", "5d", "5m", [])
    except Exception:
        data = None
    if not data or not data.get("candles"):
        send_text(chat_id, "⚠️ Candle data unavailable right now. Try again in a minute.")
        return
    ist = datetime.now(IST)
    day = ist.strftime("%Y-%m-%d")
    target_start = shifted_midnight(day)
    candles = data["candles"]
    lines = [f"📏 <b>Levels — {day}</b>"]

    or_bars = [b for b in candles if target_start + 33300 <= b["time"] < target_start + 34200]
    if len(or_bars) >= 3:
        or_high = max(b["high"] for b in or_bars[:3])
        or_low = min(b["low"] for b in or_bars[:3])
        lines.append(f"<pre>OR High : {or_high:.2f}\nOR Low  : {or_low:.2f}</pre>")
    else:
        lines.append("<i>Opening Range still forming (09:15–09:30 IST).</i>")

    prev_days = sorted({(b["time"] // 86400) for b in candles if b["time"] < target_start})
    if prev_days:
        prev_start = prev_days[-1] * 86400
        prev_bars = [b for b in candles if b["time"] // 86400 == prev_days[-1]]
        if prev_bars:
            pdh = max(b["high"] for b in prev_bars)
            pdl = min(b["low"] for b in prev_bars)
            pdc = prev_bars[-1]["close"]
            pp = (pdh + pdl + pdc) / 3
            r1 = 2 * pp - pdl
            s1 = 2 * pp - pdh
            lines.append(
                f"<pre>PDH   : {pdh:.2f}\nPDL   : {pdl:.2f}\nPDC   : {pdc:.2f}\n"
                f"PP    : {pp:.2f}\nR1    : {r1:.2f}\nS1    : {s1:.2f}</pre>")
    send_text(chat_id, "\n".join(lines))


def cmd_news(chat_id):
    """On-demand view of the same 3 headlines the 3-hourly wire uses."""
    try:
        data = tools.get_news()
    except Exception:
        data = None
    items = news_desk.rank(((data or {}).get("items") or []), limit=3)
    if not items:
        send_text(chat_id, "⚠️ No fresh market headlines right now.")
        return
    lines = ["📰 <b>Nifty-Moving Headlines</b>", ""]
    for i, it in enumerate(items, 1):
        title = html.escape(str(it.get("title") or "").strip())
        link = html.escape(str(it.get("link") or ""), quote=True)
        lines.append(f"<b>{i}. <a href=\"{link}\">{title}</a></b>")
        lines.append(f"   {news_desk.badge(it.get('bias'))} · <i>{html.escape(news_desk.likely_impact(it))}</i>")
        lines.append("")
    lines.append("<i>Headline read-through only — not a trade signal.</i>")
    send_text(chat_id, "\n".join(lines), disable_preview=False)


def cmd_status(chat_id):
    rows = db("SELECT day, bar_ts, strike, cp, sl_level, entry_spot, status, trail_stage, created_at "
              "FROM tracked_trades WHERE chat_id=? AND status IN ('active','alerted') "
              "ORDER BY created_at DESC", (str(chat_id),), fetch="all") or []
    if not rows:
        send_text(chat_id, "📭 No active tracked trades.\n<i>Tap ✅ Buy This on a signal alert to track one.</i>")
        return
    lines = ["📍 <b>Active Tracked Trades</b>"]
    stage_names = {0: "none", 1: "cost-SL", 2: "profit-lock"}
    for day, bar_ts, strike, cp, sl, entry, status, stage, _ in rows:
        lines.append(
            f"• NIFTY {strike} {cp} · entry {entry:.2f} · SL {sl:.2f} · "
            f"trail {stage_names.get(int(stage or 0), 'none')} · since {day}")
    lines.append("<i>Exit/reversal alerts arrive automatically.</i>")
    send_text(chat_id, "\n".join(lines))


def cmd_myplan(chat_id, user):
    if is_admin_chat(chat_id):
        send_text(chat_id, "👑 <b>ADMIN</b>\nFull control via /admin panel.")
        return
    eff = effective_status(user)
    if eff == "approved":
        days_left = max(0, int(((user[4] or 0) - time.time()) // 86400))
        send_text(chat_id, f"✅ <b>APPROVED</b> — {days_left} day{'s' if days_left != 1 else ''} left.")
    elif eff == "trial":
        send_text(chat_id, "🎁 <b>1 FREE ELITE SIGNAL ACTIVE</b>\n"
                           "Your next signal scoring ≥ "
                           f"{payments.trial_min_score()} arrives free, then upgrade to continue.")
    elif eff == "banned":
        send_text(chat_id, "🚫 Access suspended.")
    elif eff == "expired":
        send_text(chat_id, "⌛ <b>EXPIRED</b>\nRenew to keep receiving live signals.")
        payments.send_plan_menu(tg, chat_id)
    else:
        send_text(chat_id, "⏳ <b>PENDING</b>\nNo active plan.")
        payments.send_plan_menu(tg, chat_id)


GUIDE = (
    "📖 <b>Commands</b>\n"
    "/market — Nifty, Sensex, Bank Nifty, India VIX\n"
    "/levels — OR High/Low, PDH/PDL, pivots\n"
    "/news — the 3 headlines most likely to move Nifty\n"
    "/status — your tracked trades\n"
    "/myplan — subscription status\n\n"
    "On every 🚨 alert, tap <b>✅ Buy This (Track Exit)</b> to track the trade "
    "and receive instant exit/reversal alerts.\n" + DISCLAIMER)


def handle_message(msg):
    # 1) Payment first — never blocked by status checks
    if msg.get("successful_payment"):
        try:
            payments.handle_successful_payment(db, tg, msg)
            # Stars payers also get the VIP invite, same as manual UPI
            payer = str((msg.get("from") or {}).get("id") or (msg.get("chat") or {}).get("id") or "")
            if payer:
                row = get_user(payer)
                if row and str(row[3]) == "approved":
                    deliver_vip_access(payer, 7, float(row[4] or (time.time() + 7 * 86400)))
        except Exception:
            log.exception("successful_payment handling failed")

    chat = msg.get("chat") or {}
    if str(chat.get("type") or "private") != "private":
        return
    cid = str(chat.get("id") or "")
    if not cid:
        return
    text = str(msg.get("text") or "").strip()

    try:
        user, is_new = upsert_user(msg)
    except Exception:
        log.exception("upsert_user failed")
        return
    if user is None:
        return

    if is_new and not is_admin_chat(cid):
        frm = msg.get("from") or {}
        display = " ".join(x for x in [str(frm.get("first_name") or ""), str(frm.get("last_name") or "")] if x).strip()
        try:
            notify_admin_new_user(cid, display or str(frm.get("username") or cid),
                                  str(frm.get("username") or ""))
        except Exception:
            log.exception("admin notify failed")

    eff = effective_status(user)
    if eff == "banned":
        return

    # payment proof: screenshot / PDF / UTR text from a non-active subscriber
    if eff != "approved" and not is_admin_chat(cid):
        has_media = bool(msg.get("photo") or msg.get("document"))
        looks_like_utr = bool(text) and not text.startswith("/") and \
            bool(re.search(r"\b\d{9,18}\b", text))
        if has_media or looks_like_utr:
            try:
                forward_payment_proof(msg, cid, text=text)
            except Exception:
                log.exception("payment proof forwarding failed")
            return

    if not text:
        return
    cmd = text.split()[0].split("@")[0].lower()
    try:
        if cmd in ("/start", "/help"):
            if eff == "approved" or is_admin_chat(cid):
                send_text(cid, GUIDE)
            else:
                header_status = "trial" if eff == "trial" else "pending"
                payments.send_plan_menu(tg, cid, ustatus=header_status)
        elif cmd == "/myplan":
            cmd_myplan(cid, user)
        elif cmd == "/market":
            cmd_market(cid)
        elif cmd == "/levels":
            cmd_levels(cid)
        elif cmd == "/news":
            cmd_news(cid)
        elif cmd == "/status":
            cmd_status(cid)
        elif cmd.startswith("/"):
            send_text(cid, "Unknown command. Try /help.")
    except Exception:
        log.exception("command failed: %s", cmd)
        send_text(cid, "⚠️ Something went wrong. Try again shortly.")


# --------------------------------------------------------------------------- webhook
def webhook_secret_ok():
    got = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not TELEGRAM_WEBHOOK_SECRET:
        return False
    return hmac.compare_digest(got, TELEGRAM_WEBHOOK_SECRET)


@app.route("/api/telegram/webhook", methods=["POST"])
def telegram_webhook():
    if not webhook_secret_ok():
        return ("", 403)
    update = request.get_json(silent=True) or {}
    try:
        if update.get("pre_checkout_query"):
            payments.handle_pre_checkout(tg, update["pre_checkout_query"])
        elif update.get("callback_query"):
            handle_callback(update["callback_query"])
        elif update.get("message"):
            handle_message(update["message"])
        return ("", 200)
    except Exception:
        log.exception("webhook update failed")
        return (jsonify({"ok": False}), 500)


# --------------------------------------------------------------------------- admin API
def admin_key_ok():
    got = request.headers.get("X-Admin-Key") or request.args.get("key") or ""
    if not ADMIN_PANEL_KEY:
        return False
    return hmac.compare_digest(str(got), ADMIN_PANEL_KEY)


def require_admin():
    if admin_key_ok():
        return None
    return (jsonify({"error": "unauthorized"}), 401)


@app.route("/")
def root_redirect():
    return Response("SignalSutra desk runs in Telegram. Admin panel: /admin\n",
                    mimetype="text/plain"), 200


@app.route("/admin")
def admin_page():
    return send_from_directory(os.path.join(BASE_DIR, "public"), "admin.html")

_QR_CANDIDATES = ("qr.png", "qr.jpg", "qr.jpeg", "upi-qr.png", "upi-qr.jpg",
                  "upi_qr.png", "upi_qr.jpg")
_IMAGE_EXT = (".png", ".jpg", ".jpeg")


def _find_qr():
    """Locate the UPI QR inside the repo: public/ first, then qr/, then root.

    Whatever the filename, the file only has to be an image in one of those
    folders — `/qr.png` always serves it.
    """
    folders = [os.path.join(BASE_DIR, d) for d in ("public", "qr")] + [BASE_DIR]
    for folder in folders:                      # 1. preferred names
        for name in _QR_CANDIDATES:
            path = os.path.join(folder, name)
            if os.path.isfile(path):
                return path
    for folder in folders:                      # 2. any image in those folders
        if not os.path.isdir(folder):
            continue
        for name in sorted(os.listdir(folder)):
            path = os.path.join(folder, name)
            if name.lower().endswith(_IMAGE_EXT) and os.path.isfile(path):
                return path
    return None


@app.route("/qr.png")
@app.route("/qr")
def upi_qr():
    """Serve the UPI QR from the repo.

    Set `UPI_QR_URL=/qr.png` and put the image anywhere the finder looks
    (`public/`, `qr/`, or the repo root). Telegram fetches it from this app,
    so a **private** GitHub repo works and nothing is hosted elsewhere.
    """
    path = _find_qr()
    if not path:
        return Response(
            "No QR image found. Add your UPI QR as public/qr.png (or qr/qr.png)\n",
            mimetype="text/plain"), 404
    return send_file(path, max_age=3600)


_REQ_ENV = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TELEGRAM_WEBHOOK_SECRET",
            "DATABASE_URL", "ADMIN_PANEL_KEY")


def _sample_sig(day):
    """A fake but well-formed signal used by ?send_test=1."""
    spot = 25000.0
    lots, max_risk, lot_size = engine.suggest_lots(spot, spot - 20.0)
    return {"day": day, "bar_ts": int(time.time()), "strike": int(round(spot / 50.0) * 50),
            "cp": "CE", "entry_spot": spot, "sl_level": spot - 20.0, "score": 88,
            "adx": 27.0, "rsi": 61.0, "buckets": 5,
            "suggested_lots": (lots, max_risk, lot_size),
            "text": "SAMPLE ALERT (diagnostic)\nNIFTY 25000 CE\nBuy above 25,020 · SL 25,000"}


@app.route("/api/admin/diag")
def admin_diag():
    """One-call health check: why am I not getting signals?

    GET /api/admin/diag?key=ADMIN_KEY            -> JSON report
    GET /api/admin/diag?key=ADMIN_KEY&send_test=1 -> also DMs you a sample signal
    """
    denied = require_admin()
    if denied:
        return denied

    now = time.time()
    ist = datetime.now(IST)
    day = ist.strftime("%Y-%m-%d")
    tsec = ist.hour * 3600 + ist.minute * 60 + ist.second
    weekday = ist.weekday() < 5
    in_session = weekday and 33300 <= tsec <= 55800
    hints = []
    out = {"checked_at": ist.strftime("%Y-%m-%d %H:%M:%S IST"), "verdict": hints}

    # ---- env ----
    missing = [k for k in _REQ_ENV if not env(k)]
    qr_path = payments.find_local_qr()
    qr_rel = os.path.relpath(qr_path, BASE_DIR) if qr_path else None
    out["env"] = {"missing": missing,
                  "channels": {"free": bool(FREE_CHANNEL_ID), "vip": bool(VIP_CHANNEL_ID)},
                  "upi": {"id": bool(env("UPI_PAYMENT_ID")),
                          "qr_url": env("UPI_QR_URL") or "",
                          "qr_file": qr_rel,
                          "qr_kb": round(os.path.getsize(qr_path) / 1024.0, 1) if qr_path else None,
                          "qr_mode": ("upload" if qr_path else
                                      ("url" if env("UPI_QR_URL", "").startswith("http") else "text-only"))}}
    if missing:
        hints.append(f"❌ Env missing: {', '.join(missing)} — Render me add karo, warna bot kaam nahi karega.")
    if not env("UPI_PAYMENT_ID"):
        hints.append("❌ UPI_PAYMENT_ID khaali hai — iske bina plan menu me QR photo kabhi nahi jayegi "
                     "(code me shart: QR + UPI ID dono chahiye). Render env me apna UPI id daalo.")
    elif not qr_path and not env("UPI_QR_URL", "").startswith("http"):
        hints.append("❌ UPI QR image nahi mili — `public/qr.png` ya `qr/upi_qr.jpg` upload karo "
                     "(ya UPI_QR_URL me koi direct https link daalo).")

    # ---- clock / session ----
    out["clock"] = {"now_ist": ist.strftime("%H:%M:%S"), "day": day,
                    "weekday": ist.strftime("%A"), "market_day": bool(weekday),
                    "in_session": bool(in_session),
                    "signal_window": "09:30-15:10 IST (entries)",
                    "news_window": "09:15-15:30 IST, every 3h"}
    if not weekday:
        hints.append("ℹ️ Aaj weekend hai — signals sirf Mon-Fri aate hain.")
    elif not in_session:
        hints.append(f"ℹ️ Market session ke bahar ({ist:%H:%M} IST). Signals 09:30-15:10 IST me hi bante hain.")

    # ---- database ----
    try:
        rows = db("SELECT status, COUNT(*) FROM bot_users GROUP BY status", fetch="all") or []
        counts = {r[0]: int(r[1]) for r in rows}
        me = get_user(str(TELEGRAM_CHAT_ID)) if TELEGRAM_CHAT_ID else None
        out["database"] = {
            "ok": True, "users": counts,
            "admin_chat_id": TELEGRAM_CHAT_ID,
            # row order: chat_id, username, first_name, status, paid_until, free_used, ...
            "your_account": ({"status": me[3], "paid_until": me[4],
                              "days_left": (round((me[4] - now) / 86400.0, 1)
                                            if (me[4] or 0) > 0 else None)}
                             if me else "not registered — bot ko /start bhejo"),
            "signals_today": int((db("SELECT COUNT(*) FROM orb_signals WHERE day=?", (day,),
                                     fetch="one") or [0])[0]),
            "last_scan": (db("SELECT attempted FROM orb_scan WHERE day=?", (day,),
                             fetch="one") or [None])[0],
        }
        st = out["database"]["your_account"]
        if isinstance(st, dict):
            if st["status"] == "approved" and (st["paid_until"] or 0) > now:
                pass
            elif st["status"] == "trial":
                hints.append("ℹ️ Tum trial pe ho — sirf 1 signal milega, aur wo bhi score "
                             f"≥ {payments.trial_min_score()} pe. Poora access: /admin se apne aap ko Approve karo.")
            else:
                hints.append(f"❌ Tumhara account status = {st['status']} — isliye tumhe signal nahi mil raha. "
                             "/admin kholo → apni row → Approve 30d.")
        if counts.get("approved", 0) == 0:
            hints.append("❌ Ek bhi approved user nahi hai — signals kisi ko bhi nahi ja rahe. /admin se approve karo.")
        last_scan = out["database"]["last_scan"]
        if in_session and (not last_scan or now - float(last_scan) > 900):
            mins = "kabhi nahi" if not last_scan else f"{int((now - float(last_scan)) / 60)} min pehle"
            hints.append(f"❌ Aaj koi cron scan nahi chala (last: {mins}). cron-job.org set karo: "
                         "*/5 9-15 * * 1-5, Asia/Kolkata → /api/orb-history")
    except Exception as exc:
        out["database"] = {"ok": False, "error": str(exc)[:300]}
        hints.append(f"❌ Database error: {str(exc)[:120]} — DATABASE_URL check karo (sslmode=require).")

    # ---- feed + engine ----
    try:
        cd = tools.get_candles("^NSEI", "5d", "5m", engine.INDICATOR_REQUESTS)
        bars = cd.get("candles") or []
        last = bars[-1]
        real_ts = last["time"] - 19800            # feed uses shifted (IST-as-UTC) epochs
        age_min = round((now - real_ts) / 60.0, 1)
        out["feed"] = {"ok": True, "bars": len(bars),
                       "last_bar_ist": datetime.fromtimestamp(last["time"], timezone.utc
                                                              ).strftime("%Y-%m-%d %H:%M"),
                       "last_price": last["close"], "age_min": age_min}
        if age_min > 20 and in_session:
            hints.append(f"❌ Feed purana hai (last bar {age_min} min pehle) — yfinance atak gaya ho sakta hai.")

        start = shifted_midnight(day)
        t_start = start
        opening = [next((b for b in bars if b["time"] == t_start + off), None)
                   for off in (33300, 33600, 33900)]
        adx_vals = [p for p in ((cd.get("indicators") or {}).get("ADX") or {}).get("ADX", [])]
        atr_vals = (cd.get("indicators") or {}).get("ATR") or []
        eng = {}
        if all(opening):
            or_high = max(b["high"] for b in opening)
            or_low = min(b["low"] for b in opening)
            eng["opening_range"] = {"high": round(or_high, 2), "low": round(or_low, 2),
                                    "width": round(or_high - or_low, 2),
                                    "bull_trigger": round(or_high * (1 + engine.BREAKOUT_BUF_PCT), 2),
                                    "bear_trigger": round(or_low * (1 - engine.BREAKOUT_BUF_PCT), 2)}
            atr_ref = next((a["value"] for a in atr_vals if a["value"]), None)
            if atr_ref:
                eng["or_vs_atr"] = {"or_width": round(or_high - or_low, 2),
                                    "atr": round(atr_ref, 2),
                                    "allowed": [round(engine.OR_ATR_MIN * atr_ref, 2),
                                                round(engine.OR_ATR_MAX * atr_ref, 2)]}
        rva = eng.get("or_vs_atr")
        if rva:
            lo, hi = rva["allowed"]
            if not (lo <= rva["or_width"] <= hi):
                hints.append(f"❌ Opening range bahut {'tight' if rva['or_width'] < lo else 'wide'} hai "
                             f"({rva['or_width']} pts vs ATR {rva['atr']}; allowed {lo}-{hi}). "
                             "Engine fakeout se bachne ke liye aaj entry nahi lega — ye by design hai. "
                             "Chaho to SIG_OR_ATR_MIN / SIG_OR_ATR_MAX ko 0.2 / 3.0 karo.")
        if adx_vals:
            eng["adx_last"] = round(adx_vals[-1]["value"], 1)
            eng["adx_min_required"] = engine.MIN_ADX
            if eng["adx_last"] < engine.MIN_ADX:
                hints.append(f"ℹ️ ADX {eng['adx_last']} < {engine.MIN_ADX} — trend kamzor hai, engine jaan-boojh ke chup hai.")
        eng["thresholds"] = {"min_score": engine.MIN_SCORE, "min_buckets": engine.MIN_BUCKETS,
                             "max_per_side": engine.MAX_PER_SIDE_PER_DAY,
                             "cooldown_min": engine.COOLDOWN_SEC // 60}
        resolved, sigs = engine.scan_nifty_signals(cd, day, start, int(now) + 19800, day)
        eng["would_fire_now"] = len(sigs)
        out["engine"] = eng
        if in_session and not sigs:
            hints.append("ℹ️ Abhi koi setup qualify nahi hua — ye normal hai (engine sirf A+ "
                         "breakout leta hai). Din me 0 signal aana galat nahi hai.")
    except Exception as exc:
        out["feed"] = {"ok": False, "error": str(exc)[:300]}
        hints.append(f"❌ Candle feed fail: {str(exc)[:120]}")

    # ---- publication trail ----
    try:
        out["published"] = {
            "signals_today": [{"bar_ts": r[0], "cp": r[1], "strike": r[2], "score": r[3]}
                              for r in (db("SELECT bar_ts, cp, strike, score FROM orb_signals "
                                           "WHERE day=? ORDER BY bar_ts DESC LIMIT 3", (day,),
                                           fetch="all") or [])],
            "news_today": int((db("SELECT COUNT(*) FROM news_notified WHERE day=?", (day,),
                                  fetch="one") or [0])[0]),
            "morning_sent": bool(db("SELECT 1 FROM morning_sent WHERE day=?", (day,), fetch="one")),
            "eod_sent": bool(db("SELECT 1 FROM eod_sent WHERE day=?", (day,), fetch="one")),
        }
    except Exception as exc:
        out["published"] = {"error": str(exc)[:200]}

    # ---- optional live delivery test ----
    if request.args.get("send_test") == "1":
        try:
            sig = _sample_sig(day)
            text, markup = signal_alert_parts(sig)
            ok = bool((tg("sendMessage", {"chat_id": TELEGRAM_CHAT_ID, "text": text,
                                          "parse_mode": "HTML", "reply_markup": markup,
                                          "disable_web_page_preview": True}) or {}).get("ok"))
            out["send_test"] = {"sent": ok, "to": TELEGRAM_CHAT_ID}
            hints.append("✅ Test signal bhej diya — Telegram me dikha? Nahi to TELEGRAM_CHAT_ID galat hai."
                         if ok else "❌ Test signal fail — token/chat id check karo.")
        except Exception as exc:
            out["send_test"] = {"sent": False, "error": str(exc)[:200]}

    if not hints:
        hints.append("✅ Sab theek lag raha hai — signal na aana sirf setup ki kami hai, bug nahi.")
    return jsonify(out)


@app.route("/qr/<path:filename>")
def upi_qr_file(filename):
    """Direct file access: /qr/upi_qr.jpg works too (images only).

    Handy when you'd rather point UPI_QR_URL at the real file path than at the
    /qr.png alias. Only image extensions are served, never source files.
    """
    if not filename.lower().endswith(_IMAGE_EXT):
        return Response("Only image files are served here.\n", mimetype="text/plain"), 404
    for folder in (os.path.join(BASE_DIR, "qr"), os.path.join(BASE_DIR, "public"), BASE_DIR):
        if os.path.isfile(os.path.join(folder, filename)):
            return send_from_directory(folder, filename, max_age=3600)
    return Response(
        "Image not found. Uploaded it to public/ or qr/ ?\n", mimetype="text/plain"), 404


@app.route("/api/admin/users")
def admin_users():
    denied = require_admin()
    if denied:
        return denied
    try:
        ensure_db()
        rows = db("SELECT chat_id, username, first_name, status, paid_until, free_used, first_seen, last_seen "
                  "FROM bot_users ORDER BY last_seen DESC", fetch="all") or []
    except RuntimeError as exc:
        return (jsonify({"error": str(exc)}), 503)
    now = time.time()
    users, counts = [], {"approved": 0, "trial": 0, "pending": 0, "expired": 0, "banned": 0}
    for r in rows:
        user = r
        eff = effective_status(user)
        counts[eff] = counts.get(eff, 0) + 1
        days_left = max(0, int(((r[4] or 0) - now) // 86400)) if r[3] == "approved" else 0
        users.append({"chat_id": r[0], "username": r[1], "first_name": r[2], "status": r[3],
                      "effective_status": eff, "paid_until": r[4], "days_left": days_left,
                      "free_used": r[5], "last_seen": r[7]})
    try:
        sig_today = db("SELECT COUNT(*) FROM orb_signals WHERE day=?",
                       (datetime.now(IST).strftime("%Y-%m-%d"),), fetch="one")[0]
    except Exception:
        sig_today = 0
    try:
        active_trades = db("SELECT COUNT(*) FROM tracked_trades WHERE status IN ('active','alerted')",
                           fetch="one")[0]
    except Exception:
        active_trades = 0
    pending_proofs = 0
    try:
        pending_proofs = int(db("SELECT COUNT(*) FROM payment_requests WHERE status='pending'",
                                fetch="one")[0])
    except Exception:
        pass

    summary = {"total": len(users), **counts, "signals_today": sig_today,
               "active_trades": active_trades, "pending_proofs": pending_proofs,
               "channels": {"free": bool(FREE_CHANNEL_ID), "vip": bool(VIP_CHANNEL_ID)}}
    return jsonify({"users": users, "summary": summary})


@app.route("/api/admin/payment-requests")
def admin_payment_requests():
    denied = require_admin()
    if denied:
        return denied
    try:
        ensure_db()
        rows = db("SELECT id, chat_id, kind, text, status, created_at FROM payment_requests "
                  "ORDER BY created_at DESC LIMIT 100", fetch="all") or []
    except RuntimeError as exc:
        return (jsonify({"error": str(exc)}), 503)
    return jsonify({"requests": [
        {"id": r[0], "chat_id": r[1], "kind": r[2], "text": r[3],
         "status": r[4], "created_at": r[5]} for r in rows]})


@app.route("/api/admin/proof-action", methods=["POST"])
def admin_proof_action():
    denied = require_admin()
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    try:
        req_id = int(body.get("id"))
        action = str(body.get("action") or "")
        days = int(body.get("days") or 7)
    except (TypeError, ValueError):
        return (jsonify({"error": "bad request"}), 400)
    if action not in ("approve", "reject"):
        return (jsonify({"error": "bad request"}), 400)
    try:
        row = db("SELECT chat_id, status FROM payment_requests WHERE id=?", (req_id,), fetch="one")
        if not row:
            return (jsonify({"error": "not found"}), 404)
        cid, status = str(row[0]), str(row[1])
        if status != "pending":
            return (jsonify({"error": f"already {status}"}), 409)
        db("UPDATE payment_requests SET status=? WHERE id=?",
           ("approved" if action == "approve" else "rejected", req_id))
        if action == "approve":
            now = time.time()
            existing = get_user(cid)
            if existing:
                base = max(now, existing[4] or 0)
                paid_until = base + days * 86400
                db("UPDATE bot_users SET status='approved', paid_until=?, free_used=1, last_seen=? "
                   "WHERE chat_id=?", (paid_until, now, cid))
            else:
                paid_until = now + days * 86400
                db("INSERT INTO bot_users (chat_id, username, first_name, status, paid_until, free_used, first_seen, last_seen) "
                   "VALUES (?, '', '', 'approved', ?, 1, ?, ?)", (cid, paid_until, now, now))
            log_manual_payment(cid, days, f"proof-{req_id}")
            deliver_vip_access(cid, days, paid_until)
        else:
            send_text(cid, "❌ <b>Payment could not be verified.</b>\n"
                           "Please re-send the UTR / reference number or contact the admin.")
        return jsonify({"ok": True})
    except RuntimeError as exc:
        return (jsonify({"error": str(exc)}), 503)
    except Exception:
        log.exception("proof action failed")
        return (jsonify({"error": "db error"}), 500)


@app.route("/api/admin/user-action", methods=["POST"])
def admin_action():
    denied = require_admin()
    if denied:
        return denied
    ensure_db()
    body = request.get_json(silent=True) or {}
    cid = str(body.get("chat_id") or "").strip()
    action = str(body.get("action") or "").strip()
    days = body.get("days", 7)
    try:
        days = int(days)
    except (TypeError, ValueError):
        days = 7
    if not cid or action not in ("approve", "trial", "ban", "revoke", "unban", "delete"):
        return (jsonify({"error": "bad request"}), 400)
    now = time.time()
    try:
        existing = get_user(cid)
        if action == "delete":
            db("DELETE FROM bot_users WHERE chat_id=?", (cid,))
        elif action == "approve":
            if existing:
                base = max(now, existing[4] or 0)
                db("UPDATE bot_users SET status='approved', paid_until=?, free_used=1, last_seen=? WHERE chat_id=?",
                   (base + days * 86400, now, cid))
            else:
                db("INSERT INTO bot_users (chat_id, username, first_name, status, paid_until, free_used, first_seen, last_seen) "
                   "VALUES (?, '', '', 'approved', ?, 1, ?, ?)", (cid, now + days * 86400, now, now))
            log_manual_payment(cid, days, "admin-panel")
            try:
                paid_until = float((get_user(cid) or [0] * 5)[4] or (now + days * 86400))
                deliver_vip_access(cid, days, paid_until)
            except Exception:
                log.exception("panel delivery failed for %s", cid)
        elif action == "trial":
            if existing:
                db("UPDATE bot_users SET status='trial', free_used=0 WHERE chat_id=?", (cid,))
            else:
                db("INSERT INTO bot_users (chat_id, username, first_name, status, paid_until, free_used, first_seen, last_seen) "
                   "VALUES (?, '', '', 'trial', 0, 0, ?, ?)", (cid, now, now))
        elif action == "ban":
            if existing:
                db("UPDATE bot_users SET status='banned' WHERE chat_id=?", (cid,))
            else:
                db("INSERT INTO bot_users (chat_id, username, first_name, status, paid_until, free_used, first_seen, last_seen) "
                   "VALUES (?, '', '', 'banned', 0, 0, ?, ?)", (cid, now, now))
        elif action == "revoke":
            if existing:
                db("UPDATE bot_users SET status='pending', paid_until=0 WHERE chat_id=?", (cid,))
        elif action == "unban":
            if existing:
                new_status = "approved" if (existing[4] or 0) > now else "pending"
                db("UPDATE bot_users SET status=? WHERE chat_id=?", (new_status, cid))
        return jsonify({"ok": True})
    except RuntimeError as exc:
        return (jsonify({"error": str(exc)}), 503)
    except Exception:
        log.exception("admin action failed")
        return (jsonify({"error": "db error"}), 500)


# --------------------------------------------------------------------------- cron / health
@app.route("/api/orb-history", methods=["HEAD", "GET", "POST"])
def orb_history():
    """cron-job.org target: HEAD every 5 min in market hours = keep-alive + fresh scan."""
    try:
        result = scan_orb()
        return jsonify(result)
    except RuntimeError as exc:          # DATABASE_URL missing etc.
        log.warning("orb-history: %s", exc)
        return (jsonify({"error": str(exc)}), 503)
    except Exception:
        log.exception("orb-history scan failed")
        return (jsonify({"error": "scan failed"}), 500)


@app.route("/health")
def health():
    return "ok", 200


# --------------------------------------------------------------------------- boot
def setup_webhook():
    base = env("RENDER_EXTERNAL_URL")
    if not TELEGRAM_BOT_TOKEN or not base or not TELEGRAM_WEBHOOK_SECRET:
        log.info("webhook setup skipped (token/url/secret incomplete)")
        return
    try:
        r = requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/setWebhook", json={
            "url": f"{base}/api/telegram/webhook",
            "secret_token": TELEGRAM_WEBHOOK_SECRET,
            "allowed_updates": ["message", "callback_query", "pre_checkout_query"],
            "drop_pending_updates": True,
        }, timeout=15)
        log.info("setWebhook: %s", r.json())
    except Exception as exc:
        log.warning("setWebhook failed: %s", exc)


if env("SKIP_STARTUP_HOOKS") != "1":
    db_init()
    setup_webhook()
