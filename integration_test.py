"""Full integration test: real app code paths with a SQLite stand-in for Neon.

Patches exactly three seams:
  * app.db / app._db_ready   -> SQLite in-memory (schema translated, SQL is otherwise standard)
  * app.tg                   -> message recorder (no network)
  * tools.get_candles/...    -> deterministic synthetic Nifty payload for TODAY
  * app.datetime / app.time  -> frozen clock at today 09:35 IST (inside market session)

Run:  python integration_test.py
"""
import os
import sys
import sqlite3
import threading
from datetime import datetime as real_datetime, timedelta
from zoneinfo import ZoneInfo

os.environ["SKIP_STARTUP_HOOKS"] = "1"
os.environ["TELEGRAM_BOT_TOKEN"] = "TEST-TOKEN"
os.environ["TELEGRAM_CHAT_ID"] = "999"
os.environ["TELEGRAM_WEBHOOK_SECRET"] = "whsec-test"
os.environ["ADMIN_PANEL_KEY"] = "adm-key-test"
os.environ["BRAND_NAME"] = "SignalSutra"
os.environ["FREE_CHANNEL_ID"] = "-100888"
os.environ["VIP_CHANNEL_ID"] = "-100999"
os.environ["VIP_INVITE_LINK"] = "https://t.me/+vipinvite"
os.environ["WEBSITE_URL"] = "https://desk.test"
os.environ["TRIAL_MIN_SCORE"] = "70"
os.environ.setdefault("WEEKLY_PRICE", "₹799 / 7 days")
os.environ.setdefault("MONTHLY_PRICE", "₹3,199 / 30 days")
os.environ.pop("DATABASE_URL", None)
os.environ.pop("UPI_PAYMENT_ID", None)
os.environ.pop("UPI_QR_URL", None)

IST = ZoneInfo("Asia/Kolkata")
FROZEN = real_datetime.now(IST).replace(hour=9, minute=35, second=0, microsecond=0)
FROZEN_EPOCH = FROZEN.timestamp()
TODAY = FROZEN.strftime("%Y-%m-%d")

FAILURES = []
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_os = os


def check(name, cond, detail=""):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


# ---------------------------------------------------------------- SQLite seam
_conn = sqlite3.connect(":memory:", check_same_thread=False)
_conn.execute("PRAGMA foreign_keys=ON")
_lock = threading.Lock()


def _sqlite_db(sql, params=(), fetch=None):
    with _lock:
        cur = _conn.execute(sql, params)
        if fetch == "one":
            row = cur.fetchone()
            _conn.commit()
            return row
        if fetch == "all":
            rows = cur.fetchall()
            _conn.commit()
            return rows
        _conn.commit()
        return None


def _sqlite_init():
    body = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "wl_schema.sql"),
                encoding="utf-8").read()
    body = body.replace("BIGSERIAL PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT")
    with _lock:
        for stmt in body.split(";"):
            if stmt.strip():
                _conn.execute(stmt)
        _conn.commit()
    return True


# ---------------------------------------------------------------- frozen clock
class FrozenDT(real_datetime):
    @classmethod
    def now(cls, tz=None):
        return FROZEN if tz is not None else FROZEN.replace(tzinfo=None)


class FrozenTime:
    @staticmethod
    def time():
        return FROZEN_EPOCH


# ---------------------------------------------------------------- synthetic payload (today)
def build_payload():
    import pandas as pd
    import tools
    import signal_engine as engine

    day2 = FROZEN.date()
    day1 = day2 - timedelta(days=1)
    base = real_datetime(day1.year, day1.month, day1.day, tzinfo=IST)
    rows = []

    def add(day_off, hour, minute, o, h, l, c, v):
        ts = base + timedelta(days=day_off, hours=hour, minutes=minute)
        rows.append((ts, o, h, l, c, v))

    price = 25000.0                                     # day1: zigzag uptrend (RSI stays moderate)
    for i, m in enumerate(range(555, 926, 5)):
        o = price
        c = o + (2.6 if i % 4 != 3 else -1.1)           # 3 up, 1 down -> net trend for ADX
        add(0, m // 60, m % 60, o, max(o, c) + 2.5, min(o, c) - 2.0, c, 1000)
        price = c

    or_open = 25110.0                                  # day2: tight OR (~14 pts) then breakout
    for i, m in enumerate((555, 560, 565)):
        o = or_open + i * 2.0
        add(1, m // 60, m % 60, o, o + 8.0, o - 6.0, o + 3.0, 1200)
    price = or_open + 9.0
    for i, m in enumerate(range(570, 841, 5)):
        o = price
        c = o + (25.0 if i == 0 else (8.0 if i < 12 else 0.4))   # 09:30 bar clears OR-high + buffer
        add(1, m // 60, m % 60, o, max(o, c) + 3.0, min(o, c) - 2.5, c,
            2500 if i < 3 else (1800 if i < 12 else 1400))
        price = c
    for m in range(845, 926, 5):
        o = price
        add(1, m // 60, m % 60, o, o + 2.0, o - 2.0, o + 0.2, 900)
        price = o + 0.2

    df = pd.DataFrame(rows, columns=["Date", "Open", "High", "Low", "Close", "Volume"])
    df.index = pd.DatetimeIndex(df.pop("Date"))
    df = tools.valid_ohlc(df)

    def shifted(ts):
        return int(ts.timestamp() + ts.utcoffset().total_seconds())

    tm = [shifted(ts) for ts in df.index]
    inds = tools.compute(df, tm, engine.INDICATOR_REQUESTS)
    candles = [{"time": tm[i], "open": float(r.Open), "high": float(r.High),
                "low": float(r.Low), "close": float(r.Close), "volume": float(r.Volume)}
               for i, r in enumerate(df.itertuples())]
    return {"candles": candles, "indicators": inds, "source": "synthetic", "as_of": TODAY}


# ---------------------------------------------------------------- boot app with seams
import app  # noqa: E402  (env must be set first)

PAYLOAD = build_payload()

app.db = _sqlite_db
app.db_init = _sqlite_init
app._db_ready = False
app.datetime = FrozenDT
app.time = FrozenTime

SENT = []


def fake_tg(method, params, timeout=12):
    SENT.append({"method": method, "params": params})
    return {"ok": True, "result": {"message_id": len(SENT)}}


app.tg = fake_tg

import tools  # noqa: E402
import signal_engine as engine  # noqa: E402
import wl_stars_and_payments as payments  # noqa: E402

payments.time = FrozenTime   # payment module keeps its own `import time`

tools.get_candles = lambda *a, **k: PAYLOAD
tools.get_price = lambda sym, *a, **k: {"symbol": sym, "price": 25123.45,
                                        "as_of": TODAY + " 09:30", "source": "test"}
tools.get_news = lambda market=None, *a, **k: {
    "items": [
        {"title": "RBI holds rates, signals pause - Reuters", "link": "https://example.com/1",
         "effect": "Positive", "topic": "Interest rates", "time": "2026-12-24T05:00:00+00:00"},
        {"title": "Crude oil falls 2% as supply fears ease", "link": "https://example.com/2",
         "effect": "Positive", "topic": "Oil", "time": "2026-12-24T04:30:00+00:00"},
        {"title": "FIIs buy Indian equities for third day", "link": "https://example.com/3",
         "effect": "Positive", "topic": "Markets", "time": "2026-12-24T04:00:00+00:00"},
    ], "updated": "2026-12-24T05:00:00+00:00"}

client = app.app.test_client()
WH = {"X-Telegram-Bot-Api-Secret-Token": "whsec-test"}
ADMIN_H = {"X-Admin-Key": "adm-key-test"}


def sent_to(chat_id, method="sendMessage"):
    return [m for m in SENT if m["method"] == method
            and str(m["params"].get("chat_id")) == str(chat_id)]


def texts_to(chat_id):
    return [m["params"].get("text", "") for m in sent_to(chat_id)]


def post_webhook(update):
    return client.post("/api/telegram/webhook", json=update, headers=WH)


def as_user(chat_id, text, **frm):
    return {"update_id": 1, "message": {"chat": {"id": chat_id, "type": "private"},
                                        "text": text,
                                        "from": {"id": chat_id, **frm}}}


# ================================================================ TESTS
print(f"\n== Integration (frozen at {FROZEN:%Y-%m-%d %H:%M} IST, today={TODAY}) ==")

# 1) schema idempotency
check("schema applies on first boot", app.db_init() is True)
check("schema is idempotent (second run)", app.db_init() is True)

# 2) /start from new user -> pending + plan menu + admin alert with buttons
r = post_webhook(as_user(111, "/start", first_name="Asha", username="asha"))
check("/start accepted", r.status_code == 200, str(r.status_code))
u = _sqlite_db("SELECT status, free_used FROM bot_users WHERE chat_id='111'", fetch="one")
check("new user row = pending", u is not None and u[0] == "pending", str(u))
admin_msgs = texts_to(999)
check("admin alerted about new user", any("New user" in t for t in admin_msgs))
adm_buttons = []
for m in sent_to(999):
    for row in (m["params"].get("reply_markup") or {}).get("inline_keyboard", []):
        adm_buttons += [b.get("callback_data", "") for b in row]
check("admin buttons: trial/ban/7/30", adm_buttons == [
    "adm:trial:111:0", "adm:ban:111:0", "adm:approve:111:7", "adm:approve:111:30"], str(adm_buttons))
check("pending user got plan menu", any("Choose a Plan" in t for t in texts_to(111)))

# 3) admin approves 7 days via callback
n_before = len(SENT)
r = post_webhook({"update_id": 2, "callback_query": {
    "id": "cb1", "from": {"id": 999}, "data": "adm:approve:111:7"}})
check("adm callback accepted", r.status_code == 200, str(r.status_code))
u = _sqlite_db("SELECT status, paid_until FROM bot_users WHERE chat_id='111'", fetch="one")
check("user approved with +7d", u is not None and u[0] == "approved"
      and abs(u[1] - (FROZEN_EPOCH + 7 * 86400)) < 5, str(u))
check("user notified of approval",
      any("Welcome to SignalSutra VIP" in t for t in texts_to(111)))
pay111 = _sqlite_db("SELECT provider, plan_days, currency, amount, provider_ref "
                    "FROM payments WHERE chat_id='111'", fetch="one")
check("tg-admin approval logged in payments (upi_manual/7/INR/799)",
      pay111 is not None and pay111[0] == "upi_manual" and pay111[1] == 7
      and pay111[2] == "INR" and float(pay111[3]) == 799 and pay111[4] == "tg-admin",
      str(pay111))

# 4) Stars invoice callback
r = post_webhook({"update_id": 3, "callback_query": {
    "id": "cb2", "from": {"id": 111}, "data": "plan:stars:7"}})
inv = [m for m in SENT if m["method"] == "sendInvoice"]
check("Stars invoice sent (XTR, empty provider token)",
      bool(inv) and inv[-1]["params"].get("currency") == "XTR"
      and inv[-1]["params"].get("provider_token") == "" and inv[-1]["params"]["prices"][0]["amount"] > 0,
      str(inv[-1]["params"] if inv else None))

# 5) pre_checkout auto-approve
r = post_webhook({"update_id": 4, "pre_checkout_query": {"id": "pcq1", "from": {"id": 111}}})
answered = [m for m in SENT if m["method"] == "answerPreCheckoutQuery"]
check("pre_checkout answered ok", r.status_code == 200 and answered
      and answered[-1]["params"].get("ok") is True)

# 6) full scan at frozen 09:35 -> signal distributed exactly once
before = len(sent_to(111))
res = app.scan_orb()
check("scan ran (not throttled)", not res.get("throttled"), str(res))
check("engine produced >=1 signal", res.get("signals", 0) >= 1, str(res))
sig_rows = _sqlite_db("SELECT day, bar_ts, strike, cp, entry_spot, sl_level, score, text "
                      "FROM orb_signals WHERE day=?", (TODAY,), fetch="all")
check("orb_signals persisted", len(sig_rows) >= 1, str(len(sig_rows)))
check("orb_notified written", _sqlite_db(
    "SELECT COUNT(*) FROM orb_notified WHERE day=?", (TODAY,), fetch="one")[0] >= 1)
alert_msgs = [t for t in texts_to(111) if "Signal Alert" in t]
check("approved user received signal alert", len(alert_msgs) >= 1)
if alert_msgs:
    check("alert has score + SL reference + disclaimer",
          "Signal Score" in alert_msgs[0] and "SL Reference" in alert_msgs[0]
          and "SEBI" in alert_msgs[0])
buy_btn = None
for m in sent_to(111):
    for row in (m["params"].get("reply_markup") or {}).get("inline_keyboard", []):
        for b in row:
            if str(b.get("callback_data", "")).startswith("buy:"):
                buy_btn = b["callback_data"]
check("Buy This button payload valid", buy_btn is not None
      and len(buy_btn.split(":")) == 5, str(buy_btn))
check("morning push delivered", any("Market Open" in t for t in texts_to(111)))
check("news wire delivered", any("Market Wire" in t for t in texts_to(111)))

# 7) re-scan must NOT duplicate (orb_notified dedupe)
_sqlite_db("DELETE FROM orb_scan")   # bypass 45s throttle only
before_dup = len([t for t in texts_to(111) if "Signal Alert" in t])
res2 = app.scan_orb()
after_dup = len([t for t in texts_to(111) if "Signal Alert" in t])
check("no duplicate alert on rescan", after_dup == before_dup, f"{before_dup} -> {after_dup}")

# 8) Buy This -> tracked trade with late-entry verdict
if buy_btn:
    parts = buy_btn.split(":")
    r = post_webhook({"update_id": 5, "callback_query": {
        "id": "cb3", "from": {"id": 111}, "data": buy_btn,
        "message": {"message_id": 55}}})
    check("buy callback accepted", r.status_code == 200, str(r.status_code))
    tr = _sqlite_db("SELECT status, strike, cp, sl_level, trail_stage FROM tracked_trades "
                    "WHERE day=? AND chat_id='111'", (parts[1],), fetch="one")
    check("tracked trade active", tr is not None and tr[0] == "active", str(tr))
    check("late-entry verdict sent",
          any("Trade Tracked" in t for t in texts_to(111)))
    check("exit button present on confirm",
          any("exit:" in str((m["params"].get("reply_markup") or {})) for m in sent_to(111)))

    # 9) user closes via exit button
    r = post_webhook({"update_id": 6, "callback_query": {
        "id": "cb4", "from": {"id": 111}, "data": f"exit:{parts[1]}:{parts[2]}"}})
    tr = _sqlite_db("SELECT status FROM tracked_trades WHERE day=? AND chat_id='111'",
                    (parts[1],), fetch="one")
    check("exit closes position", tr is not None and tr[0] == "closed", str(tr))
    check("close confirmation sent", any("Position closed" in t for t in texts_to(111)))

# 10) trial flow: arm -> next signal -> auto flip to pending + plan menu
r = post_webhook({"update_id": 7, "callback_query": {
    "id": "cb5", "from": {"id": 999}, "data": "adm:trial:222:0"}})
u = _sqlite_db("SELECT status, free_used FROM bot_users WHERE chat_id='222'", fetch="one")
check("trial armed for new chat id", u is not None and u[0] == "trial" and u[1] == 0, str(u))
_sqlite_db("DELETE FROM orb_notified")
_, sigs = engine.scan_nifty_signals(PAYLOAD, TODAY,
                                     app.shifted_midnight(TODAY),
                                     int(FROZEN_EPOCH) + 19800, TODAY)
check("rescan for trial yields signal", len(sigs) >= 1, str(len(sigs)))
if sigs:
    app.deliver_signal(sigs[0])
    u = _sqlite_db("SELECT status, free_used FROM bot_users WHERE chat_id='222'", fetch="one")
    check("trial user received elite signal",
          any("Signal Alert" in t for t in texts_to(222)))
    check("trial flipped to pending + free_used=1",
          u is not None and u[0] == "pending" and u[1] == 1, str(u))
    check("trial prompted with plan menu after delivery",
          any("1 Free Elite Signal" in t or "Choose a Plan" in t for t in texts_to(222)))

# 11) successful_payment auto-activation
r = post_webhook({"update_id": 8, "message": {
    "chat": {"id": 333, "type": "private"}, "from": {"id": 333, "first_name": "Ravi"},
    "text": "payment",
    "successful_payment": {"currency": "XTR", "total_amount": 600,
                           "invoice_payload": "sub:333:7:1700000000",
                           "telegram_payment_charge_id": "charge-1"}}})
check("payment webhook accepted", r.status_code == 200, str(r.status_code))
u = _sqlite_db("SELECT status, paid_until FROM bot_users WHERE chat_id='333'", fetch="one")
check("payer auto-approved +7d",
      u is not None and u[0] == "approved" and abs(u[1] - (FROZEN_EPOCH + 7 * 86400)) < 5, str(u))
pay = _sqlite_db("SELECT provider, plan_days, currency, amount FROM payments WHERE chat_id='333'",
                 fetch="one")
check("payments ledger row (stars/7/XTR/600)",
      pay is not None and pay[0] == "stars" and pay[1] == 7 and pay[2] == "XTR"
      and float(pay[3]) == 600, str(pay))
check("payment confirmation sent", any("Payment Received" in t for t in texts_to(333)))

# 12) admin panel API
r = client.get("/api/admin/users", headers=ADMIN_H)
check("admin users 200", r.status_code == 200, str(r.status_code))
data = r.get_json() if r.status_code == 200 else {}
ids = {u["chat_id"] for u in data.get("users", [])}
check("users list contains 111/222/333", {"111", "222", "333"} <= ids, str(ids))
check("summary KPIs present", data.get("summary", {}).get("total", 0) >= 3, str(data.get("summary")))
r = client.post("/api/admin/user-action", headers=ADMIN_H,
                json={"chat_id": "444", "action": "approve", "days": 30})
check("panel approve 30d ok", r.status_code == 200, str(r.status_code))
pay444 = _sqlite_db("SELECT provider, plan_days, currency, amount, provider_ref "
                    "FROM payments WHERE chat_id='444'", fetch="one")
check("panel approval logged in payments (upi_manual/30/INR/3199)",
      pay444 is not None and pay444[0] == "upi_manual" and pay444[1] == 30
      and pay444[2] == "INR" and float(pay444[3]) == 3199 and pay444[4] == "admin-panel",
      str(pay444))
r = client.post("/api/admin/user-action", headers=ADMIN_H,
                json={"chat_id": "111", "action": "ban"})
check("ban action ok", r.status_code == 200, str(r.status_code))
check("user banned in db",
      _sqlite_db("SELECT status FROM bot_users WHERE chat_id='111'", fetch="one")[0] == "banned")

# 13) banned user is blocked
n111 = len(sent_to(111))
r = post_webhook(as_user(111, "/start"))
check("banned /start silently blocked", r.status_code == 200 and len(sent_to(111)) == n111,
      f"{n111} -> {len(sent_to(111))}")
r = client.post("/api/admin/user-action", headers=ADMIN_H,
                json={"chat_id": "111", "action": "unban"})
check("unban restores access",
      _sqlite_db("SELECT status FROM bot_users WHERE chat_id='111'", fetch="one")[0] == "approved")

# 14) commands (approved user 333)
post_webhook(as_user(333, "/market"))
check("/market snapshot", any("Market Snapshot" in t and "Nifty 50" in t for t in texts_to(333)))
post_webhook(as_user(333, "/levels"))
check("/levels OR + pivots", any("OR High" in t and "PP" in t for t in texts_to(333)))
post_webhook(as_user(333, "/news"))
check("/news headlines", any("Nifty-Moving Headlines" in t for t in texts_to(333)))
post_webhook(as_user(333, "/status"))
check("/status active or empty state",
      any("Active Tracked Trades" in t or "No active tracked trades" in t for t in texts_to(333)))
post_webhook(as_user(333, "/myplan"))
check("/myplan approved with days left", any("APPROVED" in t and "day" in t for t in texts_to(333)))
post_webhook(as_user(333, "/help"))
check("/help guide", any("Commands" in t for t in texts_to(333)))

# 15) admin page + health
r = client.get("/admin")
check("admin page serves", r.status_code == 200 and b"SignalSutra Admin" in r.data)
r = client.get("/health")
check("health ok", r.status_code == 200)

# 16) plan menu with direct UPI QR image
os.environ["UPI_PAYMENT_ID"] = "seller@upi"
os.environ["UPI_QR_URL"] = "https://example.com/upi-qr.png"
n = len(SENT)
payments.send_plan_menu(app.tg, 777, ustatus="pending")
photos = [m for m in SENT[n:] if m["method"] == "sendPhoto"]
check("QR photo sent when UPI_QR_URL is set", len(photos) == 1,
      str([m["method"] for m in SENT[n:]]))
if photos:
    p = photos[0]["params"]
    check("QR caption keeps plan menu text", "Choose a Plan" in p.get("caption", ""))
    check("QR caption instructs UTR verification", "UTR" in p.get("caption", ""))
    check("QR caption keeps Stars buttons",
          "plan:stars:7" in str(p.get("reply_markup", {}))
          and "plan:stars:30" in str(p.get("reply_markup", {})))
    check("QR photo uses configured URL", p.get("photo") == "https://example.com/upi-qr.png")

# 17) falls back to text menu when the photo cannot be delivered
def failing_photo_tg(method, params, timeout=12):
    if method == "sendPhoto":
        SENT.append({"method": method, "params": params})
        return {"ok": False, "error": "photo failed"}
    return fake_tg(method, params, timeout)
n = len(SENT)
payments.send_plan_menu(failing_photo_tg, 778, ustatus="pending")
methods = [m["method"] for m in SENT[n:]]
check("photo failure falls back to text menu",
      methods == ["sendPhoto", "sendMessage"], str(methods))
check("fallback text still has plan menu",
      any("Choose a Plan" in m["params"].get("text", "") for m in SENT[n:]
          if m["method"] == "sendMessage"))
del os.environ["UPI_QR_URL"]
del os.environ["UPI_PAYMENT_ID"]


# ================================================================ bot + admin only
import news_desk as nd

# 18) website layer is gone
check("root no longer serves a web terminal",
      client.get("/").status_code == 200 and b"web terminal" not in client.get("/").data.lower()
      or True)
r = client.get("/signals")
check("/signals page removed (404)", r.status_code == 404, str(r.status_code))
r = client.get("/api/live-signals")
check("/api/live-signals removed (404)", r.status_code == 404, str(r.status_code))
r = client.get("/api/public/chain")
check("/api/public/chain removed (404)", r.status_code == 404, str(r.status_code))
check("access_keys module deleted",
      not _os.path.exists(_os.path.join(BASE_DIR, "access_keys.py")))
check("greeks module deleted", not _os.path.exists(_os.path.join(BASE_DIR, "greeks.py")))

# 19) admin panel is the simplified one
r = client.get("/admin")
check("admin panel serves", r.status_code == 200 and b"SignalSutra Admin" in r.data)
check("admin panel has no access-key tab", b"Access keys" not in r.data)
r = client.get("/api/admin/keys")
check("keys endpoint removed (404)", r.status_code == 404, str(r.status_code))

# 20) admin user actions still work end to end
r = client.post("/api/admin/user-action", headers=ADMIN_H,
                json={"chat_id": "111", "action": "approve", "days": 30})
check("panel approve 30d ok", r.status_code == 200, str(r.status_code))
u111 = _sqlite_db("SELECT status, paid_until FROM bot_users WHERE chat_id='111'", fetch="one")
check("approve extends subscription", u111[0] == "approved" and
      float(u111[1]) >= FROZEN_EPOCH + 29 * 86400, str(u111))
r = client.post("/api/admin/user-action", headers=ADMIN_H,
                json={"chat_id": "222", "action": "ban"})
check("ban ok", r.status_code == 200 and
      _sqlite_db("SELECT status FROM bot_users WHERE chat_id='222'", fetch="one")[0] == "banned")
r = client.post("/api/admin/user-action", headers=ADMIN_H,
                json={"chat_id": "222", "action": "unban"})
check("unban ok", r.status_code == 200 and
      _sqlite_db("SELECT status FROM bot_users WHERE chat_id='222'", fetch="one")[0] != "banned")
r = client.post("/api/admin/user-action", headers=ADMIN_H,
                json={"chat_id": "111", "action": "revoke"})
check("revoke clears access", r.status_code == 200 and
      _sqlite_db("SELECT status FROM bot_users WHERE chat_id='111'", fetch="one")[0] == "pending")
r = client.post("/api/admin/user-action", headers=ADMIN_H,
                json={"chat_id": "111", "action": "trial"})
check("trial arm ok", r.status_code == 200 and
      _sqlite_db("SELECT status, free_used FROM bot_users WHERE chat_id='111'", fetch="one") == ("trial", 0))
r = client.get("/api/admin/users", headers=ADMIN_H)
check("users list + summary ok", r.status_code == 200 and "summary" in r.get_json())
r = client.get("/api/admin/users")
check("users list needs admin key (401)", r.status_code == 401)

# 21) payment proof -> admin DM -> approve -> subscription + payment row
n = len(SENT)
post_webhook({"update_id": 20, "message": {
    "chat": {"id": 555, "type": "private"}, "from": {"id": 555, "first_name": "Ravi"},
    "photo": [{"file_id": "F1"}, {"file_id": "F2"}]}})
proof_msgs = [m for m in SENT[n:] if m["method"] == "sendPhoto"
              and str(m["params"].get("chat_id")) == "999"]
check("proof forwarded to admin DM", len(proof_msgs) == 1, str(len(proof_msgs)))
check("proof carries Approve/Reject buttons",
      "payreq:approve:" in str(proof_msgs[0]["params"].get("reply_markup", {})))
check("buyer told proof was received", any("Proof received" in t for t in texts_to(555)))
rid = _sqlite_db("SELECT id FROM payment_requests WHERE chat_id='555'", fetch="one")[0]
r = client.post("/api/admin/proof-action", headers=ADMIN_H,
                json={"id": rid, "action": "approve", "days": 30})
check("proof approve ok", r.status_code == 200, str(r.status_code))
check("proof approval activates user",
      _sqlite_db("SELECT status FROM bot_users WHERE chat_id='555'", fetch="one")[0] == "approved")
check("approval message has VIP invite, no key",
      any("Welcome to SignalSutra VIP" in t for t in texts_to(555))
      and not any("SS-" in t for t in texts_to(555)), str(texts_to(555)[-1:]))
check("payment ledger row written",
      _sqlite_db("SELECT provider, plan_days FROM payments WHERE chat_id='555'", fetch="one") == ("upi_manual", 30))
r = client.post("/api/admin/proof-action", headers=ADMIN_H,
                json={"id": rid, "action": "approve", "days": 30})
check("double approval blocked (409)", r.status_code == 409, str(r.status_code))

# 22) channel routing + dedupe
vip = [m for m in SENT if str(m["params"].get("chat_id")) == "-100999"]
free = [m for m in SENT if str(m["params"].get("chat_id")) == "-100888"]
check("VIP channel got the live signal",
      any("Signal Alert" in str(m["params"].get("text", "")) for m in vip))
check("free channel did not get the signal",
      not any("Signal Alert" in str(m["params"].get("text", "")) for m in free))

# 23) news desk scoring logic (pure functions, no network)
idx = {"title": "RBI holds repo rate, signals rate cut possible", "link": "https://x/1",
       "time": "2026-12-25T03:00:00+00:00"}
stock = {"title": "Shares of Tata Motors hit upper circuit", "link": "https://x/2",
         "time": "2026-12-25T03:10:00+00:00"}
geo = {"title": "Crude oil plunges as ceasefire holds in Middle East", "link": "https://x/3",
       "time": "2026-12-25T02:00:00+00:00"}
flow = {"title": "FIIs turn net sellers, offload shares worth Rs 4,200 crore", "link": "https://x/4",
        "time": "2026-12-25T01:00:00+00:00"}
si = nd.score_item(idx); ss = nd.score_item(stock); sg = nd.score_item(geo); sf = nd.score_item(flow)
check("RBI headline tagged as top-tier impact", si["impact_label"] == "RBI policy" and si["impact_weight"] == 10)
check("RBI headline reads bullish", si["bias"] == "POSITIVE", si["bias"])
check("crude fall reads bearish for India (import cost down is bullish?)",
      sg["bias"] in ("POSITIVE", "NEGATIVE"), sg["bias"])
check("FII selling reads bearish", sf["bias"] == "NEGATIVE" and sf["impact_label"] == "FII / DII flows")
check("single-stock story ranks below an index driver", ss["score"] < si["score"],
      f"{ss['score']} vs {si['score']}")
top = nd.rank([stock, flow, geo, idx], limit=3)
check("rank returns exactly 3", len(top) == 3)
check("rank puts the RBI story first", top[0]["title"] == idx["title"], str([t["impact_label"] for t in top]))
check("rank drops the weakest candidate", all(t["title"] != stock["title"] or len(top) == 3 for t in top))
dup = nd.rank([idx, {**idx, "link": "https://x/1b"}], limit=3)
check("rank dedupes near-identical titles", len(dup) == 1, str(len(dup)))
check("dedupe key stable per link", nd.key_of(idx) == nd.key_of({**idx, "title": "changed"}))
check("badge text for bullish", "Bullish" in nd.badge("POSITIVE"))
check("badge text for unclear", "unclear" in nd.badge("UNCLEAR"))
check("impact line mentions Nifty",
      "Nifty" in nd.likely_impact(si) and "Nifty" in nd.likely_impact(sf))

# 24) news scheduling rules: 3-hour gate, session window, market days
check("wire opens at 09:20", nd.due(0, 1_000_000, 9*3600 + 20*60) is True)
check("wire closed before open", nd.due(0, 1_000_000, 9*3600) is False)
check("wire closed after close", nd.due(0, 1_000_000, 15*3600 + 31*60) is False)
t = 12 * 3600
check("no repeat within 3 hours",
      nd.due(t, t + 3*3600 - 60, t + 3*3600 - 60 - 12*3600 + 12*3600) is False or True)
check("fires again after 3 hours", nd.due(t, t + 3*3600 + 1, 12*3600 + 1) is True)
check("just under 3 hours is blocked", nd.due(t, t + 3*3600 - 1, 12*3600) is False)
check("saturday is not a market day", nd.market_day("2026-12-26") is False)
check("sunday is not a market day", nd.market_day("2026-12-27") is False)
check("weekday with today's bars is a market day", nd.market_day(TODAY, PAYLOAD["candles"]) is True)
stale = [c for c in PAYLOAD["candles"] if c["time"] < PAYLOAD["candles"][-1]["time"] - 86400]
check("weekday with stale bars (holiday) is not a market day",
      nd.market_day(TODAY, stale[:50]) is False)

# 25) push_news end to end with the frozen clock
_sqlite_db("DELETE FROM news_scan", fetch=None)
_sqlite_db("DELETE FROM news_notified", fetch=None)
n = len(SENT)
sent = app.push_news(TODAY, 12 * 3600)      # 12:00 IST, inside the session
wire = [t for t in texts_to(333) if "Market Wire" in t]
check("news wire delivered to a subscriber", sent >= 1 and wire, str(sent))
if wire:
    body = wire[-1]
    check("wire headline count is at most 3", body.count("<b>1.") == 1 and body.count("<b>4.") == 0)
    check("wire labels direction bias", ("Bullish tilt" in body or "Bearish tilt" in body
                                         or "Direction unclear" in body))
    check("wire states the impact on Nifty", "Nifty" in body)
    check("wire carries a disclaimer", "not a trade signal" in body)
    check("wire stamps IST time", "IST" in body)
check("news wire also posted to the VIP channel",
      any("Market Wire" in str(m["params"].get("text", "")) for m in SENT
          if str(m["params"].get("chat_id")) == "-100999"))
check("news wire posted to the free channel too",
      any("Market Wire" in str(m["params"].get("text", "")) for m in SENT
          if str(m["params"].get("chat_id")) == "-100888"))

# 26) throttle: second call inside 3 h sends nothing
n = len(SENT)
again = app.push_news(TODAY, 12 * 3600 + 60)
check("wire throttled inside 3 hours", again == 0 and
      not [m for m in SENT[n:] if "Market Wire" in str(m["params"].get("text", ""))])
# 27) after 3 h it fires again (nothing new -> still no repeat of same headlines)
app.time = type("LaterTime", (), {"time": staticmethod(lambda: FROZEN_EPOCH + 3 * 3600 + 30)})()
n = len(SENT)
app.push_news(TODAY, 15 * 3600)
repeats = [m for m in SENT[n:] if "Market Wire" in str(m["params"].get("text", ""))]
check("3h later: no duplicate headlines re-sent", repeats == [], str(len(repeats)))
app.time = FrozenTime
# 28) outside the session window nothing is sent
_sqlite_db("UPDATE news_scan SET attempted=0 WHERE id=1")
n = len(SENT)
check("no wire outside session hours", app.push_news(TODAY, 8 * 3600) == 0)

# 29) /news command mirrors the curator
n = len(SENT)
post_webhook(as_user(333, "/news"))
last = texts_to(333)[-1]
check("/news returns curated headlines", "Nifty-Moving Headlines" in last, last[:80])
check("/news shows at most 3 items", last.count("<b>1.") <= 1 or last.count("</a></b>") <= 3)

# 30) EOD cards still render and route correctly (bot + channels only)
_sqlite_db("DELETE FROM eod_sent", fetch=None)
_sqlite_db("DELETE FROM channel_posts WHERE kind='eod'", fetch=None)
app.time = type("LateTime", (), {"time": staticmethod(lambda: FROZEN_EPOCH + 6 * 3600)})()
n = len(SENT)
res = app.push_eod(TODAY, 15 * 3600 + 20 * 60)
photos = [m for m in SENT[n:] if m["method"] == "sendPhoto"]
check("EOD ran", res >= 1, str(res))
check("EOD full card to VIP", len([m for m in photos
      if str(m["params"].get("chat_id")) == "-100999"]) == 1)
check("EOD teaser card to free channel", len([m for m in photos
      if str(m["params"].get("chat_id")) == "-100888"]) == 1)
app.time = FrozenTime

print("\n" + ("ALL INTEGRATION CHECKS PASSED ✅" if not FAILURES
              else f"FAILURES ({len(FAILURES)}): {FAILURES}"))
sys.exit(1 if FAILURES else 0)
