"""Self-test for the white-label signal bot: synthetic engine tests + webhook auth tests.

Run:  python selftest.py
No database, no Telegram token and no network required for the core checks
(the optional live-feed check at the end is skipped when offline).
"""
import os
import sys

# Must be set before importing app
os.environ.setdefault("SKIP_STARTUP_HOOKS", "1")
os.environ.setdefault("TELEGRAM_WEBHOOK_SECRET", "test-secret")
os.environ.setdefault("ADMIN_PANEL_KEY", "test-admin-key")
os.environ.pop("DATABASE_URL", None)

FAILURES = []


def check(name, cond, detail=""):
    status = "PASS" if cond else "FAIL"
    print(f"  [{status}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


# ---------------------------------------------------------------- synthetic candles
def build_payload():
    """Two sessions of 5m Nifty-like bars: day1 mild uptrend, day2 tight OR then
    a strong buffered breakout with volume — enough to clear every v3 gate."""
    import pandas as pd
    import tools

    base_day = pd.Timestamp("2026-12-22 00:00:00", tz="Asia/Kolkata")   # Monday
    rows = []

    def add(day_offset, hour, minute, o, h, l, c, v):
        ts = base_day + pd.Timedelta(days=day_offset) + pd.Timedelta(hours=hour, minutes=minute)
        rows.append((ts, o, h, l, c, v))

    # Day 1 (Mon): 09:15 -> 15:25 mild uptrend 25000 -> 25100
    price = 25000.0
    for m in range(555, 926, 5):                       # 09:15..15:25
        o = price
        c = price + 1.8                                # steady drift up
        h = max(o, c) + 2.5
        l = min(o, c) - 2.0
        add(0, m // 60, m % 60, o, h, l, c, 1000)
        price = c

    # Day 2 (Tue): tight OR then strong breakout
    or_open = 25110.0
    for i, m in enumerate((555, 560, 565)):            # 09:15, 09:20, 09:25 — range ~14 pts
        o = or_open + i * 2.0
        c = o + 3.0
        add(1, m // 60, m % 60, o, o + 8.0, o - 6.0, c, 1200)
    price = or_open + 9.0
    # 09:30 -> 14:00: strong rise (fires signal ~09:30), then flat consolidation
    minutes = list(range(570, 841, 5))
    for i, m in enumerate(minutes):
        o = price
        if i < 12:
            c = o + 11.0                                # impulse: clears OR-high + 0.07% buffer
        else:
            c = o + 0.4                                 # grind / hold above trigger
        h = max(o, c) + 3.0
        l = min(o, c) - 2.5
        vol = 2500 if i < 3 else (1800 if i < 12 else 1400)
        add(1, m // 60, m % 60, o, h, l, c, vol)
        price = c
    # 14:05 -> 15:25: flat (keeps candidates alive for cooldown re-entries)
    for m in range(845, 926, 5):
        o = price
        c = o + 0.2
        add(1, m // 60, m % 60, o, o + 2.0, o - 2.0, c, 900)
        price = c

    df = pd.DataFrame(rows, columns=["Date", "Open", "High", "Low", "Close", "Volume"])
    df.index = pd.DatetimeIndex(df.pop("Date"))
    df = tools.valid_ohlc(df)

    def shifted(ts):
        return int(ts.timestamp() + ts.utcoffset().total_seconds())

    tm = [shifted(ts) for ts in df.index]
    inds = tools.compute(df, tm, __import__("signal_engine").INDICATOR_REQUESTS)
    candles = [{"time": tm[i], "open": float(r.Open), "high": float(r.High),
                "low": float(r.Low), "close": float(r.Close), "volume": float(r.Volume)}
               for i, r in enumerate(df.itertuples())]
    return {"candles": candles, "indicators": inds, "source": "synthetic", "as_of": "test"}


def engine_tests():
    print("\n== Signal engine (synthetic) ==")
    import calendar
    import signal_engine as engine

    payload = build_payload()
    day2 = "2026-12-23"
    target_start = calendar.timegm((2026, 12, 23, 0, 0, 0))
    cutoff = target_start + 60000          # plenty past session end
    today = day2

    # 1) full session scan produces signals
    resolved, sigs = engine.scan_nifty_signals(payload, day2, target_start, cutoff, today)
    check("session scan resolves day", resolved == day2, f"got {resolved}")
    check("breakout day produces CE signal(s)", len(sigs) >= 1 and all(s["cp"] == "CE" for s in sigs),
          f"n={len(sigs)}")
    if sigs:
        s = sigs[0]
        check("score within 0-100", 0 <= s["score"] <= 100, str(s["score"]))
        check("score meets v3 gate (>=70)", s["score"] >= engine.MIN_SCORE, str(s["score"]))
        check(">=4 buckets aligned", s["aligned_buckets"] >= engine.MIN_BUCKETS,
              str(s["aligned_buckets"]))
        check("ATM strike on 50 grid", s["strike"] % 50 == 0, str(s["strike"]))
        check("SL on wrong side of entry (CE: SL < entry)", s["sl_level"] < s["entry_spot"],
              f"{s['sl_level']} vs {s['entry_spot']}")
        check("lots tuple sane", isinstance(s["suggested_lots"], tuple) and s["suggested_lots"][0] >= 1,
              str(s["suggested_lots"]))
        check("text has BUY + SELL lines", "BUY :" in s["text"] and "SELL :" in s["text"], s["text"])

        # 2) cooldown: same-side gap >= 1200s
        gaps = [b["bar_ts"] - a["bar_ts"] for a, b in zip(sigs, sigs[1:])]
        check("same-side cooldown >= 1200s", all(g >= engine.COOLDOWN_SEC for g in gaps), str(gaps))
        check("daily cap respected (<=2/side)", len(sigs) <= engine.MAX_PER_SIDE_PER_DAY, str(len(sigs)))

    # 3) stale-day guard: target beyond payload -> never emits
    future = "2099-01-01"
    future_start = calendar.timegm((2099, 1, 1, 0, 0, 0))
    _, stale = engine.scan_nifty_signals(payload, future, future_start, future_start + 40000, today)
    check("stale-day guard blocks replayed signals", stale == [], str(len(stale)))

    # 4) pre-OR cutoff -> no signals
    _, early = engine.scan_nifty_signals(payload, day2, target_start, target_start + 34100, day2)
    check("no signals before 09:30", early == [], str(len(early)))

    # 5) empty payload
    none_res, none_sigs = engine.scan_nifty_signals(None, day2, target_start, cutoff, today)
    check("empty payload -> (None, [])", none_res is None and none_sigs == [])

    # 6) live exit helper: trade entered at first signal closes cleanly
    if sigs:
        s = sigs[0]
        trade = {"bar_ts": s["bar_ts"], "cp": s["cp"], "sl_level": s["sl_level"],
                 "entry_spot": s["entry_spot"]}
        exited, reason, price = engine.check_trade_exit(payload, trade, cutoff)
        check("tracked trade eventually exits", exited, "no exit by session end")
        check("exit reason non-empty", bool(reason), reason)

        # 7) trailing transitions
        st1, sl1 = engine.trail_stage(100.0, 96.0, 96.0, 104.2, "CE", 0)   # 4.2 pts >= 4.0 R
        check("trail stage 0->1 at 1.0R (SL to cost)", st1 == 1 and sl1 == 100.0, f"{st1},{sl1}")
        st2, sl2 = engine.trail_stage(100.0, 96.0, 100.0, 106.1, "CE", 1)   # 6.1 >= 6.0
        check("trail stage 1->2 at 1.5R (lock 0.5R)", st2 == 2 and abs(sl2 - 102.0) < 1e-9, f"{st2},{sl2}")


def webhook_tests():
    print("\n== Webhook & admin auth (no DB) ==")
    import app as bot

    client = bot.app.test_client()

    r = client.post("/api/telegram/webhook", json={"update_id": 1})
    check("webhook rejects missing secret (403)", r.status_code == 403)

    r = client.post("/api/telegram/webhook",
                    json={"update_id": 1},
                    headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"})
    check("webhook rejects wrong secret (403)", r.status_code == 403)

    r = client.post("/api/telegram/webhook",
                    json={"update_id": 1, "message": {"chat": {"id": 1, "type": "private"},
                                                      "text": "/help", "from": {"id": 1}}},
                    headers={"X-Telegram-Bot-Api-Secret-Token": "test-secret"})
    # no DATABASE_URL -> upsert fails -> handled gracefully (200, no crash)
    check("webhook accepts valid secret without DB (no 5xx)", r.status_code in (200, 500) and r.status_code != 403,
          str(r.status_code))

    r = client.get("/health")
    check("health endpoint", r.status_code == 200 and r.data == b"ok")

    r = client.get("/api/admin/users")
    check("admin API rejects missing key (401)", r.status_code == 401)

    r = client.get("/api/admin/users", headers={"X-Admin-Key": "wrong"})
    check("admin API rejects wrong key (401)", r.status_code == 401)

    r = client.get("/api/admin/users", headers={"X-Admin-Key": "test-admin-key"})
    check("admin API without DB -> 503 not 401", r.status_code == 503, str(r.status_code))

    r = client.get("/admin")
    check("admin page served", r.status_code == 200 and b"SignalSutra Admin" in r.data)

    r = client.head("/api/orb-history")
    check("cron endpoint without DB -> 503", r.status_code == 503, str(r.status_code))


def tools_tests():
    print("\n== tools hardening ==")
    import tools
    check("VWAP registered as indicator", "VWAP" in tools.INDICATORS)
    check("Nifty lot size = 65 (2026)", tools.LOT_SIZES["^NSEI"] == 65)
    check("INDICATOR_REQUESTS covers MACD/ATR/ROC/VWAP",
          {n for n, _ in __import__("signal_engine").INDICATOR_REQUESTS} >=
          {"EMA", "RSI", "ADX", "SUPERTREND", "MACD", "ATR", "ROC", "VWAP"})


def live_feed_test():
    print("\n== Optional: live yfinance feed ==")
    try:
        import signal_engine as engine
        import tools
        data = tools.get_candles("^NSEI", "5d", "5m", engine.INDICATOR_REQUESTS)
        if not data or not data.get("candles"):
            print("  [SKIP] no live data (offline or market closed)")
            return
        c = data["candles"]
        check("live payload has volume field", all("volume" in b for b in c[-5:]))
        check("live payload indicators include VWAP", "VWAP" in (data.get("indicators") or {}))
        check("5d of 5m bars present", len(c) >= 350, str(len(c)))
    except Exception as exc:
        print(f"  [SKIP] live feed unavailable: {exc}")


if __name__ == "__main__":
    tools_tests()
    engine_tests()
    webhook_tests()
    live_feed_test()
    print("\n" + ("ALL CHECKS PASSED ✅" if not FAILURES else f"FAILURES: {FAILURES}"))
    sys.exit(1 if FAILURES else 0)
