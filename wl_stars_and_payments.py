"""White-label payment & subscription module: Telegram Stars (XTR) + UPI fallback + 1-free-signal trial.

Plug into any Flask Telegram webhook handler:
    - On /plans or /subscribe -> send_plan_menu(tg_api, chat_id)
    - On callback_query "plan:stars:7" or "plan:stars:30" -> send_stars_invoice(...)
    - On update["pre_checkout_query"] -> handle_pre_checkout(...)
    - On update["message"]["successful_payment"] -> handle_successful_payment(...)
"""
import html as _html
import json
import os

import requests
import time


def plan_config():
    return {
        "weekly": {
            "days": 7,
            "stars": int(os.getenv("STARS_WEEKLY_PRICE", "600")),
            "inr_label": os.getenv("WEEKLY_PRICE", "₹799 / 7 days"),
            "title": "Weekly Signals (7 Days)",
            "desc": "Live Nifty 50 intraday CE/PE breakout alerts + exit tracking for 7 days.",
        },
        "monthly": {
            "days": 30,
            "stars": int(os.getenv("STARS_MONTHLY_PRICE", "2400")),
            "inr_label": os.getenv("MONTHLY_PRICE", "₹3,199 / 30 days"),
            "title": "Monthly Signals (30 Days)",
            "desc": "Live Nifty 50 intraday CE/PE breakout alerts + exit tracking for 30 days.",
        },
    }


def trial_min_score():
    try:
        return max(0, min(100, int(os.getenv("TRIAL_MIN_SCORE", "85"))))
    except (TypeError, ValueError):
        return 85


def resolve_qr_url():
    """Absolute, publicly reachable URL for the UPI QR image.

    Accepts either a full link (imgur etc.) or a repo path such as "/qr.png" —
    relative paths are turned absolute using this app's own public address, so
    the QR can live in `public/` of a *private* repo.
    """
    raw = os.getenv("UPI_QR_URL", "").strip()
    if not raw:
        return ""
    if raw.lower().startswith(("http://", "https://")):
        return raw
    base = (os.getenv("PUBLIC_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL")
            or os.getenv("WEBSITE_URL") or "").strip().rstrip("/")
    if not base:
        return ""
    return f"{base}/{raw.lstrip('/')}"


_QR_NAMES = ("qr.png", "qr.jpg", "qr.jpeg", "upi-qr.png", "upi-qr.jpg",
             "upi_qr.png", "upi_qr.jpg")
_IMG_EXT = (".png", ".jpg", ".jpeg")


def find_local_qr():
    """Locate the QR image on disk: public/, then qr/, then the repo root."""
    base = os.path.dirname(os.path.abspath(__file__))
    folders = [os.path.join(base, "public"), os.path.join(base, "qr"), base]
    for folder in folders:                                  # preferred names first
        for name in _QR_NAMES:
            path = os.path.join(folder, name)
            if os.path.isfile(path):
                return path
    for folder in folders:                                  # then any image
        if not os.path.isdir(folder):
            continue
        for name in sorted(os.listdir(folder)):
            path = os.path.join(folder, name)
            if name.lower().endswith(_IMG_EXT) and os.path.isfile(path):
                return path
    return None


def send_qr_upload(chat_id, caption, keyboard, timeout=25):
    """Upload the QR bytes straight to Telegram.

    Far more reliable than handing Telegram a URL: no cold-start timeout on
    Render's free tier, no 404 if the route/file changed, no public hosting.
    Returns the Telegram response dict, or None when it can't even try.
    """
    path = find_local_qr()
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not path or not token:
        return None
    try:
        with open(path, "rb") as fh:
            blob = fh.read()
        res = requests.post(
            f"https://api.telegram.org/bot{token}/sendPhoto",
            data={"chat_id": str(chat_id), "caption": caption, "parse_mode": "HTML",
                  "reply_markup": json.dumps(keyboard)},
            files={"photo": (os.path.basename(path), blob)},
            timeout=timeout,
        )
        return res.json()
    except Exception:
        return None


def send_plan_menu(tg_api, chat_id, ustatus="pending"):
    """Send subscription plans with Telegram Stars checkout buttons + optional UPI QR.

    When UPI_QR_URL is set (and a UPI ID exists), the menu is delivered as a
    photo caption so buyers can scan the QR directly; falls back to a plain
    text message if the photo cannot be sent.
    """
    plans = plan_config()
    upi_id = os.getenv("UPI_PAYMENT_ID", "").strip()
    qr_url = resolve_qr_url()
    brand = os.getenv("BRAND_NAME", "Nifty Signal Bot").strip()

    header = (
        "✅ <b>That was your 1 Free Elite Signal!</b>\n"
        if ustatus == "trial_done"
        else f"👋 <b>Welcome to {_html.escape(brand)}</b>\n"
    )
    upi_line = (
        f"\n<b>Alternative — UPI (scan QR):</b> <code>{_html.escape(upi_id)}</code>\n"
        f"<i>Pay, then send your Chat ID (<code>{_html.escape(str(chat_id))}</code>) "
        f"+ 12-digit UTR to admin. Access is activated after the credit is verified "
        f"in the bank app.</i>"
        if upi_id
        else ""
    )
    text = (
        f"{header}"
        f"Your Chat ID: <code>{_html.escape(str(chat_id))}</code>\n\n"
        f"<b>Choose a Plan:</b>\n"
        f"• <b>Weekly (7 days):</b> {plans['weekly']['stars']} ⭐ / {_html.escape(plans['weekly']['inr_label'])}\n"
        f"• <b>Monthly (30 days):</b> {plans['monthly']['stars']} ⭐ / {_html.escape(plans['monthly']['inr_label'])}\n"
        f"{upi_line}"
    )
    keyboard = {
        "inline_keyboard": [
            [{"text": f"⭐ Weekly — {plans['weekly']['stars']} Stars", "callback_data": "plan:stars:7"}],
            [{"text": f"⭐ Monthly — {plans['monthly']['stars']} Stars", "callback_data": "plan:stars:30"}],
        ]
    }
    if upi_id:
        # 1) upload the actual bytes (best: works even if the URL/route is off)
        res = send_qr_upload(chat_id, text, keyboard)
        if isinstance(res, dict) and res.get("ok"):
            return res
        # 2) fall back to letting Telegram fetch the URL
        if qr_url:
            res = tg_api("sendPhoto", {
                "chat_id": chat_id,
                "photo": qr_url,
                "caption": text,
                "parse_mode": "HTML",
                "reply_markup": keyboard,
            })
            if isinstance(res, dict) and res.get("ok"):
                return res
        # 3) neither worked -> plain text menu (still usable)
    return tg_api("sendMessage", {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "reply_markup": keyboard,
    })


def send_stars_invoice(tg_api, chat_id, days):
    """Send a native Telegram Stars invoice (currency='XTR', provider_token='')."""
    plans = plan_config()
    p = plans["weekly"] if int(days) == 7 else plans["monthly"]
    payload = f"sub:{chat_id}:{p['days']}:{int(time.time())}"
    return tg_api("sendInvoice", {
        "chat_id": chat_id,
        "title": p["title"],
        "description": p["desc"],
        "payload": payload,
        "provider_token": "",          # MUST be empty string for Telegram Stars
        "currency": "XTR",             # Telegram Stars currency code
        "prices": [{"label": p["title"], "amount": p["stars"]}],
    })


def handle_pre_checkout(tg_api, pre_checkout_query):
    """Approve Telegram Stars pre-checkout validation immediately."""
    qid = pre_checkout_query.get("id")
    if not qid:
        return False
    tg_api("answerPreCheckoutQuery", {"pre_checkout_query_id": qid, "ok": True})
    return True


def handle_successful_payment(db_query_fn, tg_api, message):
    """Activate subscriber in Neon PostgreSQL and log the payment row."""
    sp = message.get("successful_payment") or {}
    payload = str(sp.get("invoice_payload") or "")
    parts = payload.split(":")
    if len(parts) < 3 or parts[0] != "sub":
        return False

    chat_id = str((message.get("chat") or {}).get("id") or parts[1])
    days = int(parts[2]) if parts[2].isdigit() else 7
    total_stars = int(sp.get("total_amount") or 0)
    charge_id = str(sp.get("telegram_payment_charge_id") or "")
    now_ts = time.time()

    prev = db_query_fn(
        "SELECT paid_until FROM bot_users WHERE chat_id=?",
        (chat_id,),
        fetch="one",
    )
    base = max(now_ts, prev[0] if prev and prev[0] else 0)
    new_until = base + days * 86400

    db_query_fn(
        """INSERT INTO bot_users (chat_id, username, first_name, status, paid_until, free_used, first_seen, last_seen)
           VALUES (?, '', '', 'approved', ?, 1, ?, ?)
           ON CONFLICT(chat_id) DO UPDATE SET
             status='approved',
             paid_until=EXCLUDED.paid_until,
             free_used=1,
             last_seen=EXCLUDED.last_seen""",
        (chat_id, new_until, now_ts, now_ts),
    )
    db_query_fn(
        """INSERT INTO payments (chat_id, provider, plan_days, currency, amount, provider_ref, created_at)
           VALUES (?, 'stars', ?, 'XTR', ?, ?, ?)""",
        (chat_id, days, total_stars, charge_id, now_ts),
    )
    tg_api("sendMessage", {
        "chat_id": chat_id,
        "text": (
            f"🎉 <b>Payment Received ({total_stars} Stars)!</b>\n"
            f"Your access is active for <b>{days} days</b>. Live signals will arrive automatically.\n"
            f"Send /myplan anytime to check remaining days."
        ),
        "parse_mode": "HTML",
    })
    return True
