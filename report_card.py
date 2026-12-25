"""SignalSutra — EOD report card renderer (1080x1350, Instagram-portrait).

Two variants from the same day's real logged signals:
  * full    -> VIP channel  (all setups, entry / SL / score / outcome)
  * teaser  -> free channel (setup count + win rate, strikes redacted)

Rendered with Pillow using bundled DejaVu fonts so output is identical locally
and on Render. Returns the saved PNG path.
"""
from __future__ import annotations

import logging
import os

from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger("signalsutra.card")

W, H = 1080, 1350
BG = (11, 15, 25)          # deep navy
PANEL = (20, 27, 42)       # card panel
PANEL_2 = (26, 35, 54)
ACCENT = (0, 208, 156)     # mint/teal
ACCENT_DIM = (0, 208, 156, 40)
RED = (255, 92, 92)
TEXT = (233, 238, 248)
MUTED = (138, 152, 178)
GOLD = (255, 199, 92)

_HERE = os.path.dirname(os.path.abspath(__file__))
_FONT_DIR = os.path.join(_HERE, "assets", "fonts")


def _font(size: int, bold: bool = False, mono: bool = False) -> ImageFont.FreeTypeFont:
    if mono:
        name = "DejaVuSansMono-Bold.ttf"
    else:
        name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    path = os.path.join(_FONT_DIR, name)
    try:
        return ImageFont.truetype(path, size)
    except Exception:                                   # pragma: no cover
        log.warning("font missing %s, using default", path, exc_info=True)
        return ImageFont.load_default()


def _center(draw, y, text, font, fill):
    w = draw.textlength(text, font=font)
    draw.text(((W - w) / 2, y), text, font=font, fill=fill)


def _round_rect(draw, box, r, fill, outline=None, width=2):
    draw.rounded_rectangle(box, radius=r, fill=fill, outline=outline, width=width)


def _brand_header(draw, brand, tagline, day_label, right_note=""):
    # accent top bar
    draw.rectangle([0, 0, W, 8], fill=ACCENT)
    draw.text((70, 62), brand.upper(), font=_font(46, bold=True), fill=TEXT)
    draw.text((72, 122), tagline, font=_font(24), fill=MUTED)
    # day pill
    pill_w = draw.textlength(day_label, font=_font(26, bold=True)) + 56
    _round_rect(draw, [W - 70 - pill_w, 66, W - 70, 116], 25, PANEL_2)
    draw.text((W - 70 - pill_w + 28, 78), day_label, font=_font(26, bold=True), fill=ACCENT)
    if right_note:
        nw = draw.textlength(right_note, font=_font(22))
        draw.text((W - 70 - nw, 128), right_note, font=_font(22), fill=MUTED)
    draw.line([70, 170, W - 70, 170], fill=(38, 48, 70), width=2)


def _kpi_row(draw, kpis, y):
    """kpis = [(label, value, color), ...] laid out evenly."""
    n = max(len(kpis), 1)
    gap = 24
    total_w = W - 140
    box_w = (total_w - gap * (n - 1)) / n
    for i, (label, value, color) in enumerate(kpis):
        x0 = 70 + i * (box_w + gap)
        _round_rect(draw, [x0, y, x0 + box_w, y + 128], 20, PANEL)
        vw = draw.textlength(value, font=_font(44, bold=True))
        draw.text((x0 + (box_w - vw) / 2, y + 26), value, font=_font(44, bold=True), fill=color)
        lw = draw.textlength(label, font=_font(21))
        draw.text((x0 + (box_w - lw) / 2, y + 84), label, font=_font(21), fill=MUTED)
    return y + 128


def _signal_row(draw, y, idx, sig, redact=False):
    """One setup row: index | side+strike | entry | SL | score | result."""
    h = 104
    _round_rect(draw, [70, y, W - 70, y + h], 18, PANEL)
    # index bubble
    draw.ellipse([92, y + 30, 136, y + 74], fill=PANEL_2)
    n = str(idx)
    nw = draw.textlength(n, font=_font(24, bold=True))
    draw.text((114 - nw / 2, y + 38), n, font=_font(24, bold=True), fill=MUTED)

    side = f"{sig['cp']} {sig['strike']}" if not redact else f"{sig['cp']} ••••••"
    side_color = ACCENT if sig["cp"] == "CE" else RED
    draw.text((156, y + 22), side, font=_font(30, bold=True), fill=side_color)
    draw.text((156, y + 62), sig.get("time", ""), font=_font(20), fill=MUTED)

    cols = [("ENTRY", f"{sig['entry_spot']:,.1f}"), ("SL", f"{sig['sl_level']:,.1f}"),
            ("SCORE", f"{sig['score']}")]
    x = 420
    for label, val in cols:
        draw.text((x, y + 24), label, font=_font(17, bold=True), fill=MUTED)
        draw.text((x, y + 50), val, font=_font(26, bold=True), fill=TEXT)
        x += 150

    res = sig.get("result", "OPEN")
    if redact:
        res, rc = "VIP", GOLD
    else:
        rc = ACCENT if res == "WIN" else (RED if res == "LOSS" else MUTED)
    rw = draw.textlength(res, font=_font(24, bold=True))
    _round_rect(draw, [W - 70 - 130, y + 34, W - 70 - 22, y + 74], 20,
                (rc[0], rc[1], rc[2]))
    draw.text((W - 70 - 130 + (108 - rw) / 2, y + 40), res,
              font=_font(24, bold=True), fill=(11, 15, 25))
    return y + h


def render(day, signals, stats, brand="SignalSutra", variant="full",
           out_dir=None, tagline="Automated Options Analytics & Signal Desk"):
    """Render the card and return its path.

    signals: list of dicts {cp, strike, entry_spot, sl_level, score, time, result}
    stats:   {'total', 'wins', 'losses', 'best_score', 'nifty_close', 'nifty_chg'}
    variant: 'full' | 'teaser'
    """
    redact = variant == "teaser"
    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)

    # subtle accent glow blobs
    for cx, cy, r, a in ((900, 240, 260, 26), (140, 1180, 300, 20)):
        glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        ImageDraw.Draw(glow).ellipse([cx - r, cy - r, cx + r, cy + r],
                                     fill=(ACCENT[0], ACCENT[1], ACCENT[2], a))
        img = Image.alpha_composite(img.convert("RGBA"), glow).convert("RGB")
    draw = ImageDraw.Draw(img)

    _brand_header(draw, brand, tagline, day,
                  right_note="VIP DESK" if not redact else "PUBLIC TEASER")

    wins = stats.get("wins", 0)
    total = stats.get("total", 0)
    settled = max(stats.get("wins", 0) + stats.get("losses", 0), 0)
    wr = f"{round(100.0 * wins / settled)}%" if settled else "—"
    chg = stats.get("nifty_chg") or 0.0
    y = _kpi_row(draw, [
        ("SETUPS LOGGED", str(total), TEXT),
        ("HIT RATE", wr, ACCENT),
        ("BEST SCORE", str(stats.get("best_score", 0)), GOLD),
        ("NIFTY", f"{stats.get('nifty_close', 0):,.0f}", ACCENT if chg >= 0 else RED),
    ], 200)

    # section title
    t = "TODAY'S LOGGED SETUPS" if not redact else "WHAT VIP MEMBERS SAW TODAY"
    draw.text((70, y + 46), t, font=_font(26, bold=True), fill=MUTED)
    y += 96

    shown = signals[:6]
    if not shown:
        _round_rect(draw, [70, y, W - 70, y + 150], 20, PANEL)
        msg = "No qualifying setups today — the desk stayed flat."
        mw = draw.textlength(msg, font=_font(26))
        draw.text(((W - mw) / 2, y + 60), msg, font=_font(26), fill=MUTED)
        y += 150
    for i, sig in enumerate(shown, 1):
        y = _signal_row(draw, y, i, sig, redact=redact)
        y += 14

    if redact:
        # upsell block
        y += 12
        _round_rect(draw, [70, y, W - 70, y + 168], 20, PANEL_2, outline=ACCENT, width=3)
        _center(draw, y + 30, "UNLOCK THE FULL DESK", _font(34, bold=True), ACCENT)
        _center(draw, y + 82, "Live intraday setups · entry, SL & score on every alert",
                _font(23), TEXT)
        _center(draw, y + 120, "Strikes are hidden outside the VIP channel", _font(21), MUTED)
        y += 180

    # desk notes panel — absorbs leftover space, capped to content height
    avail = (H - 176) - (y + 16)
    if avail > 150:
        top = y + 16
        limit = H - 176
        or_hi, or_lo = stats.get("or_high"), stats.get("or_low")
        rows = []
        if or_hi and or_lo:
            rows.append(("Opening range", f"{or_lo:,.1f} — {or_hi:,.1f}"))
        if stats.get("regime"):
            rows.append(("Volatility regime", str(stats["regime"])))
        rows.append(("Win / loss", f"{stats.get('wins', 0)} W  \u00b7  {stats.get('losses', 0)} L"))
        if stats.get("avg_score"):
            rows.append(("Avg confluence score", str(stats["avg_score"])))
        settled_n = stats.get("wins", 0) + stats.get("losses", 0)
        step = 46
        need = top + 74 + step * len(rows) + (34 if settled_n else 8)
        bottom = min(need, limit)
        if bottom - top >= 70:
            _round_rect(draw, [70, top, W - 70, bottom], 20, PANEL)
            draw.text((98, top + 26), "TODAY'S DESK", font=_font(22, bold=True), fill=MUTED)
            ry = top + 74
            if ry + step * len(rows) > bottom - 12:          # compress if the frame was clamped
                step = max(30, ((bottom - 14) - ry) // max(len(rows), 1))
            for label, val in rows:
                if ry + 26 > bottom - 8:
                    break
                draw.text((98, ry), label, font=_font(21), fill=MUTED)
                vw = draw.textlength(val, font=_font(23, bold=True))
                draw.text((W - 98 - vw, ry - 1), val, font=_font(23, bold=True), fill=TEXT)
                ry += step

            if settled_n:
                bar_w = W - 196
                bx = 98
                by = min(ry + 14, bottom - 28)
                w_frac = stats["wins"] / settled_n
                _round_rect(draw, [bx, by, bx + bar_w, by + 14], 7, (34, 45, 68))
                if w_frac > 0:
                    _round_rect(draw, [bx, by, bx + max(bar_w * w_frac, 14), by + 14], 7, ACCENT)
                if w_frac < 1:
                    _round_rect(draw, [bx + bar_w * w_frac, by, bx + bar_w, by + 14], 7, RED)

    # footer
    draw.line([70, H - 132, W - 70, H - 132], fill=(38, 48, 70), width=2)
    disc = "Educational analytics only. Not investment advice. Not SEBI registered."
    _center(draw, H - 108, disc, _font(21), MUTED)
    _center(draw, H - 70, f"{brand} · automated desk · markets 09:15–15:30 IST",
            _font(21), MUTED)

    out_dir = out_dir or os.path.join(_HERE, "public", "cards")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"eod_{day}_{variant}.png")
    img.save(path, "PNG", optimize=True)
    log.info("card rendered: %s", path)
    return path
