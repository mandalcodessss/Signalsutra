# SignalSutra — Telegram Signal Bot + Admin Panel

Everything lives in Telegram. There is **no subscriber website** — the only web page
is the admin panel at `/admin`. Signals, payments, news and reports are all delivered
as bot messages.

---

## 1. What's inside

| Piece | Where | What it does |
|---|---|---|
| Signal alerts | bot DM + VIP channel | CE/PE alert with strike, entry, index SL, score, suggested lots, `✅ Buy This` button |
| Trade tracking | bot DM | live exit / reversal / trailing alerts after a subscriber taps Buy This |
| Plan menu | bot DM | UPI QR photo + Telegram Stars buttons |
| Payment proofs | bot → your DM | screenshot/UTR auto-forwarded with **Approve / Reject** buttons |
| Morning post | bot + channels | pre-market snapshot and the day's opening-range plan |
| **News wire** | bot + channels | **top 3 Nifty-moving headlines, every 3 hours, market days only** |
| EOD report | bot + channels | 1080×1350 card built from that day's real logged setups |
| **Admin panel** | `/admin` | approve / trial / ban / unban / revoke / delete + payment proofs |

Commands: `/start` `/help` `/myplan` `/market` `/levels` `/news` `/status`

---

## 2. The news wire (3-hourly Nifty impact)

`news_desk.py` turns a generic market RSS feed into *the three headlines most likely to
move NIFTY right now*.

**Scoring** — every headline gets a topic weight, a direction and a freshness ordering:

| Weight | Topic | Examples |
|---|---|---|
| 10 | RBI policy | repo rate, MPC, CRR, rate cut/hike/hold |
| 10 | US Fed | FOMC, Powell, Fed rate decisions |
| 9 | Inflation | CPI, WPI |
| 9 | FII / DII flows | net buyers/sellers, outflows |
| 8 | GDP, crude, rupee, tariffs/trade | IIP, Brent/OPEC, INR, import duty |
| 7 | Geopolitics, US markets, China, budget/SEBI | war, ceasefire, sanctions, Nasdaq |
| 6 | Index heavyweights, regulator | Reliance, HDFC Bank, Infosys, RBI/SEBI |
| 5 | Market structure | Nifty, Sensex, expiry, F&O |
| 3 | General market | everything else |

**Direction is Nifty-oriented, not literal** — some topics read backwards for an
importing economy:

* crude **falling** → 🟢 bullish (import bill down), rising → 🔴 bearish
* rupee at a **record low** → 🔴 bearish, strengthening → 🟢
* FII **sellers / outflows** → 🔴, net buyers → 🟢
* anything without a clear direction is labelled ⚪ *direction unclear* rather than guessed

**Schedule** — publication is gated three ways:
1. **Every 3 hours** (`news_scan` timestamp in the DB, so restarts don't re-send)
2. **Market days only** — weekday check *plus* a real bar for today, which also skips
   exchange holidays automatically
3. **Session hours only** — 09:15 to 15:30 IST

Each headline is sent **once ever** (`news_notified` hash), so the 3-hourly wire never
repeats a story. `/news` shows the same top-3 on demand.

---

## 3. Signal engine (v3)

Anti-fakeout 15-minute Opening Range breakout on 5-minute Nifty candles:

1. OR from the 09:15 / 09:20 / 09:25 IST bars
2. Close beyond OR high/low **+ 0.07% buffer**
3. EMA9/EMA21 stack, SuperTrend side, RSI9 band, ADX14 ≥ 20
4. **ATR regime gate** — OR width within 0.35–2.5 × ATR14
5. **Bucketed confluence score ≥ 70** with ≥ 4 of 5 families aligned
   (structure 30% · momentum 25% · trend 20% · quality 15% · context 10%)
6. 20-min same-side cooldown, max 2 signals per side per day

Exits: index SL (0.08% buffered), SuperTrend flip, ATR target, RSI exhaustion, time stop.
Tracked trades trail: 1R → SL to cost, 1.5R → lock 0.5R.
A stale-day guard makes it impossible to replay a previous session's signals.

---

## 4. Deploy (Render + Neon + cron-job.org)

**Neon** → new project, copy `DATABASE_URL` (`?sslmode=require`). Schema applies itself on boot.

**Telegram** → @BotFather `/newbot` for the token; `openssl rand -hex 24` for the webhook
secret; your chat id from @userinfobot (`TELEGRAM_CHAT_ID`); optional private channels
(`FREE_CHANNEL_ID`, `VIP_CHANNEL_ID`, invite links).

**Render** → push to GitHub → New → Blueprint (`render.yaml`) → fill the `sync: false` vars
→ deploy. Webhook self-registers; `/health` is the check.

**cron-job.org** → `HEAD https://<app>.onrender.com/api/orb-history`, `*/5 9-15 * * 1-5`,
`Asia/Kolkata`, 30s timeout — this keeps the free instance awake, runs the scan, and drives
the morning / news / EOD schedules. Add one extra 08:55 warm-up ping.

**Admin** → `/admin`, paste `ADMIN_PANEL_KEY` (kept in the browser, sent as `X-Admin-Key`).

---

## 5. Payments

Direct UPI QR is the primary route:

1. `UPI_PAYMENT_ID` + `UPI_QR_URL` → plan menu arrives as your QR photo (Stars buttons kept)
2. Buyer sends **screenshot or 12-digit UTR** in the bot
3. It's forwarded to your DM with **Approve 7d / Reject / 30d** buttons
4. **Verify the credit in your bank app before approving** — screenshots alone are forgeable
5. Approval activates the plan, sends the VIP invite, and writes an `upi_manual` row to the
   `payments` ledger

Telegram Stars remains as a zero-effort secondary checkout and activates automatically.

---

## 6. Admin panel

`/admin` — one screen, two tabs:

* **Subscribers** — status badge, days left, last seen, and actions: `Trial`, `+7d`,
  `+30d`, `Ban`, `Unban`, `Revoke`, `Delete`
* **Payment proofs** — pending count, reference/UTR text, and `Approve 7d` / `Approve 30d`
  / `Reject`

KPIs across the top: total, approved, trial, pending, expired, banned, pending proofs,
signals today.

---

## 7. Tests

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python selftest.py           # 33 offline checks (tools, engine, webhook auth)
.venv/bin/python integration_test.py   # 128 end-to-end checks (SQLite stands in for Neon)
```

The integration run patches three seams only — DB → in-memory SQLite, Telegram → a recorder,
market feed → a synthetic tape — then exercises the real code: onboarding, proof → approval,
scan → alert → VIP channel, Buy This → exit, trial flip, Stars payment, ban/unban/revoke,
all commands, the news curator (scoring, direction, 3-hour gate, holiday skip, dedupe) and
both EOD cards.

---

## 8. Environment variables

Required: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `TELEGRAM_WEBHOOK_SECRET`,
`DATABASE_URL`, `ADMIN_PANEL_KEY`. Optional: `FREE_CHANNEL_ID`, `VIP_CHANNEL_ID`,
`VIP_INVITE_LINK`, `FREE_INVITE_LINK`, `UPI_PAYMENT_ID`, `UPI_QR_URL`, prices,
`SIG_*` engine knobs, `CAPITAL_BASE`, `RISK_PER_TRADE_PCT`, `NIFTY_LOT_SIZE`.
Full annotated list in `.env.example`.

---

## 9. Notes & limitations

* Render free tier sleeps — the 5-minute cron keeps it warm during market hours only.
* Yahoo can lag at the open; the ATR regime gate and stale-day guard stop junk signals.
* Holidays are detected by "no bars today", which also suppresses the news wire — correct,
  but if the feed itself is down on a trading day the wire will also stay quiet.
* Report cards are written to `public/cards/` (ephemeral on Render) and posted to Telegram
  immediately, so nothing is lost; add S3/R2 if you want a permanent archive.
* **Educational analytics only. Not investment advice. Not SEBI registered.**
