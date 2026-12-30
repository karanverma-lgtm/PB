"""Multi-Platform Price Drop Tracker Telegram Bot (@Stockmightybot).

Monitors Amazon, Flipkart, JioMart, Reliance Digital, Croma, and Samsung product prices
and delivers automated alerts whenever a product's price drops to or below your desired target price.

Engineered for 24/7 high concurrency, non-blocking asyncio execution, HTML entity safety,
and persistent database caching across restarts.
"""

from __future__ import annotations

import os
import re
import html
import hashlib
import random
import asyncio
import logging
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, Optional, List
from dotenv import load_dotenv

from telegram import (
    Update,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.constants import ParseMode
from telegram.error import RetryAfter, TelegramError, Forbidden
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

import database
import product_service

# Load environment variables
load_dotenv()
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", 900))
RESTOCK_ONLY_TARGET = 999999999.0
DEFAULT_PRODUCT_PINCODES = ("121002", "125103", "127021")
OFFER_ALERT_COOLDOWN_HOURS = int(os.getenv("OFFER_ALERT_COOLDOWN_HOURS", 24))
BEST_PRICE_CHANGE_MIN_INR = float(os.getenv("BEST_PRICE_CHANGE_MIN_INR", "250"))
OOS_CONFIRM_CHECKS = int(os.getenv("OOS_CONFIRM_CHECKS", 2))
MULTIPIN_CONFIRM_CHECKS = int(os.getenv("MULTIPIN_CONFIRM_CHECKS", 2))
PRICE_DROP_ALERT_MIN_INR = float(os.getenv("PRICE_DROP_ALERT_MIN_INR", 500.0))
PRICE_DROP_ALERT_MIN_PCT = float(os.getenv("PRICE_DROP_ALERT_MIN_PCT", 3.0))
RATE_DROP_COOLDOWN_HOURS = int(os.getenv("RATE_DROP_COOLDOWN_HOURS", 6))

_PENDING_OOS_STRIKES: Dict[int, int] = {}
_PENDING_MULTIPIN_STATE: Dict[int, tuple] = {}

# Setup Logging
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("PriceTrackerBot")

# Suppress repetitive HTTP polling requests from filling cloud logs
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


# ---------------------------------------------------------
# Helper Functions
# ---------------------------------------------------------

async def run_blocking(func, *args, **kwargs):
    """Run blocking I/O in thread pool (compatible with Python 3.8+ and 3.9+)."""
    to_thread_fn = getattr(asyncio, "to_thread", None)
    if to_thread_fn is not None:
        return await to_thread_fn(func, *args, **kwargs)
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: func(*args, **kwargs))


def format_interval(seconds: int) -> str:
    """Format interval in seconds into human readable text (e.g. 1 hour and 30 minutes)."""
    hrs = seconds // 3600
    mins = (seconds % 3600) // 60
    parts = []
    if hrs > 0:
        parts.append(f"{hrs} hour" if hrs == 1 else f"{hrs} hours")
    if mins > 0:
        parts.append(f"{mins} minute" if mins == 1 else f"{mins} minutes")
    return " and ".join(parts) if parts else f"{seconds} seconds"


def clean_price_input(price_str: str) -> float:
    """Parse user numeric price input."""
    cleaned = price_str.replace("₹", "").replace("$", "").replace(",", "").strip()
    val = float(cleaned)
    if val <= 0:
        raise ValueError("Price must be greater than zero")
    return val


def is_restock_only(target_price: float) -> bool:
    """Return True if a tracked item is a Back-in-Stock-only alert (no target price)."""
    return target_price >= 999999000.0


def make_callback_key(item_id: str) -> str:
    """Ensure callback item key fits comfortably within Telegram's 64-byte callback_data limit."""
    if len(item_id.encode("utf-8")) <= 36:
        return item_id
    return "h" + hashlib.sha1(item_id.encode("utf-8")).hexdigest()[:15]


def safe_caption(text: str, max_len: int = 1000) -> str:
    """Ensure HTML caption fits within Telegram's 1024-char limit without breaking HTML tags."""
    if len(text) <= max_len:
        return text

    # Reserve room for ellipsis + closing tags
    truncated = text[:max_len - 25]
    # Remove any incomplete HTML tag (<...) or HTML entity (&...) at the cut boundary
    truncated = re.sub(r"<[^>]*$", "", truncated)
    truncated = re.sub(r"&[a-zA-Z0-9#]*$", "", truncated)
    truncated = truncated.rstrip() + "..."

    # Track unclosed Telegram HTML tags and close them in LIFO order
    open_tags: list[str] = []
    for m in re.finditer(r"<(/?)([a-zA-Z]+)(?:\s[^>]*)?>", truncated):
        is_close, tag = bool(m.group(1)), m.group(2).lower()
        if tag not in ("b", "i", "u", "s", "code", "pre", "a"):
            continue
        if not is_close:
            open_tags.append(tag)
        elif open_tags and open_tags[-1] == tag:
            open_tags.pop()

    for tag in reversed(open_tags):
        truncated += f"</{tag}>"

    return truncated


def format_offers_block(offers: list | None, max_items: int = 25) -> str:
    """Format all scraped bank/card/coupon offers as an HTML block for Telegram messages."""
    if not offers:
        return ""
    lines = []
    for raw in offers[:max_items]:
        txt = " ".join(str(raw).split()).strip()
        if not txt:
            continue
        if len(txt) > 120:
            txt = txt[:117].rstrip() + "..."
        lines.append(f"• {html.escape(txt)}")
    if not lines:
        return ""
    return f"\n💳 <b>Available Offers ({len(lines)}):</b>\n" + "\n".join(lines) + "\n"


def format_sellers_block(sellers: list | None, fallback_seller: str | None = None, max_items: int = 25) -> str:
    """Format all sellers and their prices as a compact HTML block for preview cards."""
    if sellers:
        lines = []
        for idx, s in enumerate(sellers[:max_items], 1):
            sname = html.escape(str(s.get("name") or "Seller"))
            sprice = html.escape(str(s.get("price") or ""))
            scond = html.escape(str(s.get("condition") or ""))
            entry = f"• #{idx} <b>{sname}</b>"
            if sprice:
                entry += f" — <code>{sprice}</code>"
            if scond:
                entry += f" <i>({scond})</i>"
            lines.append(entry)
        return f"\n🏬 <b>Sellers & Pricing ({len(sellers)}):</b>\n" + "\n".join(lines) + "\n"
    if fallback_seller:
        return f"🏬 <b>Seller:</b> <code>{html.escape(fallback_seller)}</code>\n"
    return ""


def _normalize_offer_fingerprint(text: str) -> str:
    """Normalize offer text to ignore currency/punctuation/decimal/prefix/card-wording churn."""
    s = " ".join(str(text or "").lower().split())
    s = re.sub(
        r"^(?:bank offer(?:\s*\(\d+\))?|instant bank discount|cashback|partner offers?|no cost emi|coupon|special price)\s*:\s*",
        "",
        s,
    )
    s = re.sub(r"\bselect credit cards(?:,?\s*debit cards)?\b", "select cards", s)
    s = re.sub(r"\bselect credit/debit cards\b", "select cards", s)
    s = re.sub(r"(?:₹|rs\.?|inr)\s*", "inr ", s)
    s = re.sub(r"(?<=\d),(?=\d)", "", s)
    s = re.sub(r"(\d)\.\d+\b", r"\1", s)
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    s = re.sub(r"\b(?:see|shop items|t c|details)\b", " ", s)
    return " ".join(s.split())


def _is_boilerplate_offer(text: str) -> bool:
    """Return True for evergreen/low-signal cards (GST partner, Amazon Pay ICICI, plain EMI) that oscillate frequently."""
    low = " ".join(str(text or "").lower().split())
    if not low:
        return True
    if any(k in low for k in ("partner offer", "gst invoice", "business purchase", "amazon pay icici", "amazon pay balance")):
        return True
    if ("flipkart axis" in low or "flipkart sbi" in low) and "cashback" in low and not re.search(r"₹|rs\.?|inr|\d+", low):
        return True
    if "no cost emi" in low or "emi starts at" in low or "emi interest savings" in low:
        has_instant_discount = bool(
            re.search(r"(?:₹|rs\.?|inr)\s*\d[\d,]*(?:\.\d+)?\s*(?:off|discount|instant)", low)
            or re.search(r"\d+\s*%\s*(?:off|discount|instant)", low)
        )
        if not has_instant_discount:
            return True
    return False


def _extract_offer_discount_inr(text: str) -> float:
    """Extract max discount/coupon rupee amount, ignoring minimum purchase thresholds."""
    low = " ".join(str(text or "").lower().split())
    if not low:
        return 0.0
    cleaned = re.sub(r"min(?:imum)?\s*purchase\s*value\s*(?:₹|rs\.?|inr)?\s*[\d,]+(?:\.\d+)?", " ", low)
    cleaned = re.sub(r"orders?\s*above\s*(?:₹|rs\.?|inr)?\s*[\d,]+(?:\.\d+)?", " ", cleaned)
    matches = re.findall(
        r"(?:upto|up to|flat|apply|save|additional\s+(?:flat|up to)|discount\s+(?:of|up to))\s*(?:₹|rs\.?|inr)\s*([\d,]+(?:\.\d+)?)",
        cleaned,
    )
    matches += re.findall(
        r"(?:₹|rs\.?|inr)\s*([\d,]+(?:\.\d+)?)\s*(?:off|discount|instant|coupon)",
        cleaned,
    )
    vals = []
    for m in matches:
        try:
            vals.append(float(m.replace(",", "")))
        except Exception:
            pass
    return max(vals) if vals else 0.0


def _is_generic_bank_offer(text: str) -> bool:
    """Return True for Amazon/Flipkart generic bank card/EMI offer lines."""
    low = " ".join(str(text or "").lower().split())
    if not low or "coupon" in low or "buy at" in low or "wow deal" in low:
        return False
    if re.match(r"^bank offer\s*\(\d+\)\s*:", low):
        return True
    if re.search(r"\((?:credit|debit|emi|upi|net)[^)]*\)", low):
        return True
    return bool(re.search(r"\bbank offer\b.*\bdiscount\b.*\bselect\b.*\bcard", low))


def detect_new_meaningful_offers(prev_offers: list, curr_offers: list, min_bank_jump_inr: float = 250.0) -> list:
    """Return only newly added, non-boilerplate offers (filtering minor bank drift & rotating cards)."""
    seen_fps = {_normalize_offer_fingerprint(o) for o in (prev_offers or []) if str(o).strip()}
    prev_max_bank_inr = max(
        (_extract_offer_discount_inr(o) for o in (prev_offers or []) if _is_generic_bank_offer(o)),
        default=0.0,
    )
    new_items = []
    new_fps = set()
    for raw in (curr_offers or []):
        txt = str(raw).strip()
        if not txt or _is_boilerplate_offer(txt):
            continue
        if _is_generic_bank_offer(txt):
            amt = _extract_offer_discount_inr(txt)
            if prev_max_bank_inr > 0:
                if amt < prev_max_bank_inr + min_bank_jump_inr:
                    continue
                prev_max_bank_inr = amt
        fp = _normalize_offer_fingerprint(txt)
        if fp and fp not in seen_fps and fp not in new_fps:
            new_fps.add(fp)
            new_items.append(txt)
    return new_items


def merge_offers_history(prev_offers: list, curr_offers: list, limit: int = 25) -> list:
    """Merge current and prior offers deduplicated by fingerprint so A/B layout flips stay remembered."""
    merged = []
    seen = set()
    for raw in list(curr_offers or []) + list(prev_offers or []):
        txt = str(raw).strip()
        if not txt:
            continue
        fp = _normalize_offer_fingerprint(txt)
        if fp and fp not in seen:
            seen.add(fp)
            merged.append(txt)
            if len(merged) >= limit:
                break
    return merged


def _clean_bank_name(raw: str) -> str:
    """Normalize verbose bank titles into crisp display labels for digest lines."""
    s = " ".join(str(raw or "").split()).strip(" .:-•")
    if not s:
        return "Bank"
    low = s.lower()
    if "flipkart axis" in low:
        return "Flipkart Axis"
    if "flipkart sbi" in low:
        return "Flipkart SBI"
    if "idfc first" in low:
        return "IDFC FIRST"
    if "multibank" in low or "multi bank" in low:
        return "Multi-bank"
    if "punjab national" in low:
        return "PNB"
    if "indusind" in low:
        return "IndusInd"
    if "icici" in low:
        return "ICICI"
    if "hdfc" in low:
        return "HDFC"
    if "axis" in low:
        return "Axis"
    if "kotak" in low:
        return "Kotak"
    if "sbi" in low or "state bank" in low:
        return "SBI"
    if "bob" in low or "bank of baroda" in low:
        return "BOB"
    if "hsbc" in low:
        return "HSBC"
    if "yes bank" in low:
        return "YES Bank"
    if "rbl" in low:
        return "RBL"
    if "federal" in low:
        return "Federal"
    if "onecard" in low:
        return "OneCard"
    if "au small" in low:
        return "AU Bank"
    s = re.sub(r"\s+Bank$", "", s, flags=re.IGNORECASE).strip()
    return s or "Bank"


def _parse_offer_option(offer_text: str, base_price: float) -> Optional[Dict[str, Any]]:
    """Parse a single Flipkart/Amazon offer string into net effective price, bank label, and payment mode."""
    txt = " ".join(str(offer_text or "").split())
    if not txt or base_price <= 0 or _is_boilerplate_offer(txt):
        return None
    low = txt.lower()

    # Flipkart WOW Deal: Buy at ₹75,905 (with Bank/EMI Offer)
    if "buy at" in low:
        m_net = re.search(r"buy\s+at\s*(?:₹|rs\.?|inr)\s*([\d,]+(?:\.\d+)?)", low)
        if not m_net:
            return None
        try:
            net = float(m_net.group(1).replace(",", ""))
        except Exception:
            return None
        if not (0 < net < base_price):
            return None
        return {
            "net_price": int(round(net)),
            "bank": "WOW Deal",
            "mode": "Bank / EMI offer",
            "is_emi": "emi" in low,
            "discount": round(base_price - net, 2),
        }

    # Amazon clip-on coupon: Apply ₹2000 coupon
    if "coupon" in low:
        disc = _extract_offer_discount_inr(txt)
        if not (0 < disc < base_price * 0.65):
            return None
        return {
            "net_price": int(round(base_price - disc)),
            "bank": "Coupon",
            "mode": "",
            "is_emi": False,
            "discount": disc,
        }

    disc = _extract_offer_discount_inr(txt)
    if not (0 < disc < base_price * 0.65):
        return None

    is_emi = "emi" in low
    is_nc_emi = "no cost emi" in low
    if "debit card" in low and "credit card" not in low:
        card_lbl = "debit card"
    elif "credit" in low:
        card_lbl = "credit card"
    elif "upi" in low and "credit" not in low:
        card_lbl = "UPI"
    else:
        card_lbl = "bank card"

    if is_nc_emi:
        mode = f"{card_lbl} · No Cost EMI"
    elif is_emi:
        mode = f"{card_lbl} · EMI"
    else:
        mode = card_lbl

    bank = "Select Banks"
    m_fk = re.match(r"^([^(:]+?)\s*\(", txt)
    if m_fk and "bank offer" not in m_fk.group(1).lower():
        bank = _clean_bank_name(m_fk.group(1))
    else:
        m_amz = re.search(r"\bon\s+([A-Za-z0-9 &/-]{2,35}?)\s+(?:Credit|Debit)\s+Card", txt, re.IGNORECASE)
        if m_amz and "select" not in m_amz.group(1).lower():
            bank = _clean_bank_name(m_amz.group(1))
        elif "select" in low:
            bank = "Select Bank"

    return {
        "net_price": int(round(base_price - disc)),
        "bank": bank,
        "mode": mode,
        "is_emi": is_emi,
        "discount": disc,
    }


def compute_best_price_breakdown(base_price: float, offers: list, max_tiers: int = 4) -> Dict[str, Any]:
    """Compute sorted effective net price tiers from base price + offers, grouping same-price banks."""
    base_int = int(round(float(base_price or 0.0)))
    if base_int <= 0:
        return {"base_price": 0, "best_price": 0, "tiers": []}

    dedup: Dict[tuple, Dict[str, Any]] = {}
    for raw in (offers or []):
        opt = _parse_offer_option(str(raw), float(base_price))
        if not opt:
            continue
        k = (opt["bank"].lower(), bool(opt["is_emi"]))
        prev = dedup.get(k)
        if prev is None or opt["net_price"] < prev["net_price"]:
            dedup[k] = opt

    grouped: Dict[tuple, Dict[str, Any]] = {}
    for opt in dedup.values():
        gk = (opt["net_price"], opt["mode"], bool(opt["is_emi"]))
        if gk not in grouped:
            grouped[gk] = {
                "net_price": opt["net_price"],
                "banks": [],
                "mode": opt["mode"],
                "is_emi": bool(opt["is_emi"]),
            }
        if opt["bank"] not in grouped[gk]["banks"]:
            grouped[gk]["banks"].append(opt["bank"])

    tiers = sorted(grouped.values(), key=lambda t: (t["net_price"], 0 if not t["is_emi"] else 1))
    tiers = tiers[:max_tiers]
    best_price = tiers[0]["net_price"] if tiers else base_int
    return {"base_price": base_int, "best_price": best_price, "tiers": tiers}


def _format_ist_short_now(now_utc: Optional[datetime] = None) -> str:
    """Format current timestamp in IST as '11:17 am · 30 Dec'."""
    dt_utc = now_utc or datetime.now(timezone.utc)
    dt_ist = dt_utc + timedelta(hours=5, minutes=30)
    h24 = dt_ist.hour
    ampm = "am" if h24 < 12 else "pm"
    h12 = h24 % 12 or 12
    months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    return f"{h12}:{dt_ist.minute:02d} {ampm} · {dt_ist.day} {months[dt_ist.month - 1]}"


def format_best_price_digest_messages(
    platform: str,
    entries: list,
    chunk_size: int = 5,
    now_utc: Optional[datetime] = None,
) -> List[str]:
    """Build paginated Telegram HTML digest messages matching the 🏦 Best price changed format."""
    if not entries:
        return []
    total = len(entries)
    time_str = _format_ist_short_now(now_utc)
    messages: List[str] = []

    for start_idx in range(0, total, max(1, chunk_size)):
        chunk = entries[start_idx:start_idx + max(1, chunk_size)]
        end_idx = start_idx + len(chunk)
        if total > chunk_size:
            range_tag = f" ({start_idx + 1}–{end_idx} of {total})"
        elif total > 1:
            range_tag = f" ({total})"
        else:
            range_tag = ""

        lines: List[str] = [f"🏦 <b>Best price changed · {html.escape(platform)}{range_tag}</b>", ""]
        for offset, e in enumerate(chunk):
            num = start_idx + offset + 1
            title_short = html.escape(" ".join(str(e.get("title") or "Product").split())[:95])
            prod_url = html.escape(str(e.get("url") or ""), quote=True)
            base_int = int(round(float(e.get("base_price") or 0)))
            best_int = int(round(float(e.get("best_price") or base_int)))
            prev_int = int(round(float(e.get("prev_best") or best_int)))
            tiers = e.get("tiers") or []

            lines.append(f'<a href="{prod_url}"><b>{num}. {title_short}…</b></a>')
            if tiers:
                for ti, tier in enumerate(tiers):
                    banks = tier.get("banks") or []
                    banks_str = html.escape(", ".join(banks))
                    mode = str(tier.get("mode") or "")
                    if len(banks) > 1 and mode:
                        mode = re.sub(r"\b(credit|debit) card\b", r"\1 cards", mode)
                    with_part = f" with {banks_str}" + (f" {html.escape(mode)}" if mode else "")
                    net_val = int(round(float(tier.get("net_price") or best_int)))
                    if ti == 0:
                        lines.append(f"₹{base_int:,} → 💰 <b>₹{net_val:,}</b>{with_part}")
                    else:
                        lines.append(f"📆 <b>₹{net_val:,}</b>{with_part}")
            else:
                lines.append(f"💰 <b>₹{base_int:,}</b> (base price)")

            seller = " ".join(str(e.get("seller") or "").split())
            if seller:
                lines.append(f"<i>sold by {html.escape(seller[:45])}</i>")

            diff = best_int - prev_int
            if diff < 0:
                lines.append(f"↓ <b>₹{abs(diff):,} better</b> than before (was ₹{prev_int:,})")
            elif diff > 0:
                lines.append(f"↑ <b>₹{abs(diff):,} worse</b> than before (was ₹{prev_int:,})")

            pin_summary = str(e.get("pin_summary") or "").strip()
            if pin_summary:
                lines.append(f"📍 {html.escape(pin_summary)}")
            lines.append("")

        lines.append(f"🕒 {time_str}")
        messages.append("\n".join(lines))
    return messages


def build_offers_message(product: dict, user_pin: str) -> tuple[str, InlineKeyboardMarkup]:
    """Build detailed live offers message and action keyboard for /offers command & inline button."""
    platform = product.get("platform", "Store")
    badge_escaped = html.escape(product.get("platform_badge", platform))
    title_escaped = html.escape(product["title"][:85])
    currency = product.get("currency", "₹")
    curr_price = product.get("price") or 0.0
    in_stock = product.get("in_stock", True)
    offers = product.get("offers") or []

    price_line = (
        f"💰 <b>Live Price:</b> <code>{currency}{curr_price:,.2f}</code>"
        if in_stock
        else "❌ <b>Stock Status:</b> <code>Currently Out of Stock</code>"
    )

    if offers:
        offer_lines = "\n".join(
            f"• {html.escape(' '.join(str(o).split())[:180])}" for o in offers
        )
        offers_section = f"\n💳 <b>Available Bank & Card Offers ({len(offers)}):</b>\n{offer_lines}"
    else:
        offers_section = (
            "\nℹ️ <i>No bank, credit card, or coupon offers are currently listed on this product page "
            "(some platforms load offers only at checkout).</i>"
        )

    text = (
        f"{badge_escaped} <b>{title_escaped}...</b>\n"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"{price_line}\n"
        f"📍 <b>Delivery PIN:</b> <code>{user_pin}</code>\n"
        f"{offers_section}\n"
        f"━━━━━━━━━━━━━━━━━━━"
    )
    keyboard = [
        [InlineKeyboardButton(f"🛒 View on {platform}", url=product["url"])]
    ]
    return text, InlineKeyboardMarkup(keyboard)


def build_sellers_message(seller_data: dict, user_pin: str) -> tuple[str, InlineKeyboardMarkup]:
    """Build detailed seller info message and action keyboard for /sellers command & inline button."""
    product = seller_data["product"]
    platform = product.get("platform", "Store")
    badge_escaped = html.escape(product.get("platform_badge", platform))
    title_escaped = html.escape(product["title"][:85])
    currency = product.get("currency", "₹")
    curr_price = product.get("price") or 0.0
    in_stock = product.get("in_stock", True)
    sellers = seller_data.get("sellers") or []
    all_sellers_url = seller_data.get("all_sellers_url") or product["url"]

    price_line = (
        f"💰 <b>Buy Box Price:</b> <code>{currency}{curr_price:,.2f}</code>"
        if in_stock
        else "❌ <b>Stock Status:</b> <code>Currently Out of Stock</code>"
    )

    if sellers:
        seller_lines = []
        for idx, s in enumerate(sellers[:25], 1):
            sname = html.escape(str(s.get("name") or "Seller"))
            sprice = html.escape(str(s.get("price") or ""))
            scond = html.escape(str(s.get("condition") or ""))
            parts = [f"<b>#{idx} {sname}</b>"]
            if sprice:
                parts.append(f"<code>{sprice}</code>")
            if scond:
                parts.append(f"<i>({scond})</i>")
            seller_lines.append("• " + " — ".join(parts))

        note = ""
        if platform == "Flipkart" and seller_data.get("has_other_sellers_link") and len(sellers) <= 1:
            note = "\n\nℹ️ <i>Additional sellers could not be fetched right now. Tap <b>See All Sellers</b> below to view them on Flipkart.</i>"

        sellers_section = f"\n🏬 <b>Sellers & Pricing ({len(sellers)}):</b>\n" + "\n".join(seller_lines) + note
    else:
        sellers_section = "\nℹ️ <i>Seller details are not exposed on this product page.</i>"

    text = (
        f"{badge_escaped} <b>{title_escaped}...</b>\n"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"{price_line}\n"
        f"📍 <b>Delivery PIN:</b> <code>{user_pin}</code>\n"
        f"{sellers_section}\n"
        f"━━━━━━━━━━━━━━━━━━━"
    )
    keyboard = [
        [InlineKeyboardButton("🏬 See All Sellers", url=all_sellers_url)],
        [InlineKeyboardButton(f"🛒 View on {platform}", url=product["url"])],
    ]
    return text, InlineKeyboardMarkup(keyboard)


def build_pin_count_prompt(product_id: int, product_title: str, current_pins: list[str]) -> tuple[str, InlineKeyboardMarkup]:
    """Step 1 prompt: ask how many PIN codes the user wants to track for this product."""
    title_escaped = html.escape((product_title or "Tracked Product")[:60])
    pins_display = ", ".join(f"<code>{html.escape(p)}</code>" for p in (current_pins or [database.DEFAULT_PINCODE]))
    keyboard = [
        [
            InlineKeyboardButton("1️⃣ 1 PIN", callback_data=f"pincount_{product_id}_1"),
            InlineKeyboardButton("2️⃣ 2 PINs", callback_data=f"pincount_{product_id}_2"),
            InlineKeyboardButton("3️⃣ 3 PINs", callback_data=f"pincount_{product_id}_3"),
        ],
        [
            InlineKeyboardButton("✏️ Other (Custom Count)", callback_data=f"pincount_{product_id}_custom"),
        ],
    ]
    text = (
        f"📍 <b>Set Delivery PIN Code(s) for this Product</b>\n"
        f"📦 <b>{title_escaped}...</b>\n"
        f"Current PIN(s): {pins_display}\n\n"
        f"🔢 <b>How many PIN codes</b> do you want to track for this product?"
    )
    return text, InlineKeyboardMarkup(keyboard)


def build_pin_step_prompt(product_id: int, product_title: str, target_count: int, collected_pins: list[str]) -> tuple[str, InlineKeyboardMarkup]:
    """Step 2 prompt: collect PIN #(k) of target_count using presets or Custom input."""
    title_escaped = html.escape((product_title or "Tracked Product")[:60])
    step_num = min(len(collected_pins) + 1, target_count)
    selected_str = (
        ", ".join(f"<code>{html.escape(p)}</code>" for p in collected_pins)
        if collected_pins
        else "<i>None yet</i>"
    )

    def _btn_label(p: str) -> str:
        return f"✅ {p}" if p in collected_pins else f"📍 {p}"

    keyboard = [
        [
            InlineKeyboardButton(_btn_label(DEFAULT_PRODUCT_PINCODES[0]), callback_data=f"prodpin_{product_id}_{DEFAULT_PRODUCT_PINCODES[0]}"),
            InlineKeyboardButton(_btn_label(DEFAULT_PRODUCT_PINCODES[1]), callback_data=f"prodpin_{product_id}_{DEFAULT_PRODUCT_PINCODES[1]}"),
        ],
        [
            InlineKeyboardButton(_btn_label(DEFAULT_PRODUCT_PINCODES[2]), callback_data=f"prodpin_{product_id}_{DEFAULT_PRODUCT_PINCODES[2]}"),
            InlineKeyboardButton("✏️ Enter Custom PIN", callback_data=f"prodpin_{product_id}_custom"),
        ],
    ]
    text = (
        f"📍 <b>Set PIN Code {step_num} of {target_count}</b>\n"
        f"📦 <b>{title_escaped}...</b>\n"
        f"Selected so far: {selected_str}\n\n"
        f"Tap a preset PIN below or choose <b>✏️ Enter Custom PIN</b>:"
    )
    return text, InlineKeyboardMarkup(keyboard)


def build_pincode_selector(product_id: int, product_title: str, selected_pins: list[str]) -> tuple[str, InlineKeyboardMarkup]:
    """Build multi-select PIN code editor keyboard (3 presets + Custom + Check Now)."""
    pins = database.parse_pincodes(selected_pins) or [database.DEFAULT_PINCODE]
    title_escaped = html.escape((product_title or "Tracked Product")[:60])

    def _btn_label(p: str) -> str:
        return f"✅ {p}" if p in pins else f"📍 {p}"

    keyboard = [
        [
            InlineKeyboardButton(_btn_label(DEFAULT_PRODUCT_PINCODES[0]), callback_data=f"prodpin_{product_id}_{DEFAULT_PRODUCT_PINCODES[0]}"),
            InlineKeyboardButton(_btn_label(DEFAULT_PRODUCT_PINCODES[1]), callback_data=f"prodpin_{product_id}_{DEFAULT_PRODUCT_PINCODES[1]}"),
        ],
        [
            InlineKeyboardButton(_btn_label(DEFAULT_PRODUCT_PINCODES[2]), callback_data=f"prodpin_{product_id}_{DEFAULT_PRODUCT_PINCODES[2]}"),
            InlineKeyboardButton("✏️ Custom", callback_data=f"prodpin_{product_id}_custom"),
        ],
        [
            InlineKeyboardButton("🔍 Done & Check Availability", callback_data=f"prodpin_{product_id}_done"),
        ],
    ]
    pins_display = ", ".join(f"<code>{html.escape(p)}</code>" for p in pins)
    text = (
        f"📍 <b>Manage Delivery PIN Code(s)</b>\n"
        f"📦 <b>{title_escaped}...</b>\n"
        f"Selected PIN(s): {pins_display}\n\n"
        f"Tap PINs below to toggle, choose <b>✏️ Custom</b> to add your own, "
        f"then tap <b>🔍 Done &amp; Check Availability</b>:"
    )
    return text, InlineKeyboardMarkup(keyboard)


async def send_pincode_followup(message, product_id: int, product_title: str, current_pin: str) -> None:
    """Send Step 1 follow-up after tracking starts asking how many PIN codes to track."""
    pins = database.parse_pincodes(current_pin) or [database.DEFAULT_PINCODE]
    text, reply_markup = build_pin_count_prompt(product_id, product_title, pins)
    await message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)


async def run_multi_pincode_check_and_reply(message, prod_row: dict, pins: list[str]) -> dict[str, Any]:
    """Fetch live availability sequentially across all selected PINs (avoiding burst blocks), persist status, and reply."""
    product_id = prod_row["id"]
    loading = await message.reply_text(
        f"🔍 Checking live availability across <b>{len(pins)}</b> PIN code(s): <code>{', '.join(pins)}</code>...",
        parse_mode=ParseMode.HTML,
    )
    pin_results: dict[str, Optional[dict]] = {}
    for idx, p in enumerate(pins):
        if idx > 0:
            await asyncio.sleep(1.2)
        res = await run_blocking(product_service.fetch_product, prod_row["url"], p)
        if not res:
            await asyncio.sleep(1.0)
            res = await run_blocking(product_service.fetch_product, prod_row["url"], p)
        pin_results[p] = res
    summary = summarize_multi_pincode(pin_results, prod_row.get("currency", "₹"))
    if summary["pin_status"]:
        database.update_product_pincode_status(product_id, summary["pin_status"])
        any_in_stock = any(summary["pin_status"].values())
        database.update_product_stock_status(
            product_id,
            is_in_stock=any_in_stock,
            current_price=summary["best_price"] if any_in_stock and summary["best_price"] > 0 else None,
        )

    title_escaped = html.escape(prod_row["title"][:70])
    report = (
        f"{summary['banner']}\n"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"📦 <b>{title_escaped}...</b>\n\n"
        f"{summary['summary_line']}\n\n"
        f"📍 <b>PIN Code Breakdown:</b>\n"
        f"{summary['lines_text']}\n"
        f"━━━━━━━━━━━━━━━━━━━"
    )
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(f"🛒 View on {prod_row['platform']}", url=prod_row["url"]),
            InlineKeyboardButton("📍 Edit PINs", callback_data=f"prodpin_{product_id}_menu"),
        ]
    ])
    await loading.edit_text(report, parse_mode=ParseMode.HTML, reply_markup=kb)
    return summary


async def advance_pin_wizard(
    message,
    context: ContextTypes.DEFAULT_TYPE,
    prod_row: dict,
    new_pins: list[str],
    edit_query=None,
) -> None:
    """Advance the multi-step PIN wizard when collecting PIN 1..N, and run check once N PINs are set."""
    product_id = prod_row["id"]
    user_id = prod_row["user_id"]
    wizard = context.user_data.get("pin_wizard")
    if not wizard or wizard.get("product_id") != product_id:
        return

    collected = list(wizard.get("pins") or [])
    target_count = int(wizard.get("target_count") or 1)
    for p in new_pins:
        if p not in collected and len(collected) < target_count:
            collected.append(p)
    wizard["pins"] = collected

    if len(collected) < target_count:
        text, reply_markup = build_pin_step_prompt(product_id, prod_row["title"], target_count, collected)
        if edit_query:
            try:
                await edit_query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
                return
            except Exception:
                pass
        await message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
        return

    # All N PIN codes collected!
    context.user_data.pop("pin_wizard", None)
    context.user_data.pop("awaiting_custom_pin", None)
    database.update_product_pincode(product_id, collected, user_id=user_id)

    pins_str = ", ".join(f"<code>{html.escape(p)}</code>" for p in collected)
    saved_msg = f"✅ <b>All {len(collected)} PIN code(s) saved for this product:</b> {pins_str}"
    if edit_query:
        try:
            await edit_query.edit_message_text(saved_msg, parse_mode=ParseMode.HTML)
        except Exception:
            await message.reply_text(saved_msg, parse_mode=ParseMode.HTML)
    else:
        await message.reply_text(saved_msg, parse_mode=ParseMode.HTML)

    await run_multi_pincode_check_and_reply(message, prod_row, collected)


def summarize_multi_pincode(pin_results: dict[str, dict | None], currency: str = "₹") -> dict[str, Any]:
    """Summarize availability across multiple pincodes into status tier (all/some/none) and formatted lines."""
    in_stock_pins: list[str] = []
    oos_pins: list[str] = []
    failed_pins: list[str] = []
    lines: list[str] = []
    best_price: Optional[float] = None
    best_data: Optional[dict] = None
    pin_status: dict[str, bool] = {}

    for pin, data in pin_results.items():
        if not data:
            failed_pins.append(pin)
            lines.append(f"• ⚠️ <code>{html.escape(pin)}</code> — <i>Could not verify right now</i>")
            continue
        is_in = bool(data.get("in_stock", True))
        pin_status[pin] = is_in
        p_price = data.get("price") or 0.0
        p_curr = data.get("currency") or currency
        if is_in:
            in_stock_pins.append(pin)
            price_txt = f" (<code>{p_curr}{p_price:,.2f}</code>)" if p_price > 0 else ""
            lines.append(f"• ✅ <code>{html.escape(pin)}</code> — <b>In Stock</b>{price_txt}")
            if p_price > 0 and (best_price is None or p_price < best_price):
                best_price = p_price
                best_data = data
            elif best_data is None:
                best_data = data
        else:
            oos_pins.append(pin)
            lines.append(f"• ❌ <code>{html.escape(pin)}</code> — <b>Out of Stock</b>")
            if best_data is None:
                best_data = data

    total_pins = len(pin_results)
    total_checked = len(in_stock_pins) + len(oos_pins)
    if total_checked == 0:
        tier = "unknown"
        banner = "⚠️ <b>COULD NOT VERIFY PIN CODE AVAILABILITY</b>"
        summary_line = "Please try again shortly."
    elif len(in_stock_pins) == total_pins and not failed_pins:
        tier = "all"
        banner = "🟢🎉 <b>AVAILABLE ON ALL PIN CODES!</b> 🎉🟢"
        summary_line = f"✅ In Stock on all <b>{total_pins}/{total_pins}</b> selected PIN code(s)."
    elif len(in_stock_pins) > 0:
        tier = "some"
        banner = "🟡📦 <b>AVAILABLE ON SOME PIN CODES!</b> 📦🟡"
        parts = [f"✅ In Stock on <b>{len(in_stock_pins)}/{total_pins}</b> PIN(s): <code>{', '.join(in_stock_pins)}</code>"]
        if oos_pins:
            parts.append(f"❌ Out of Stock on: <code>{', '.join(oos_pins)}</code>")
        if failed_pins:
            parts.append(f"⚠️ Could not verify: <code>{', '.join(failed_pins)}</code>")
        summary_line = "\n".join(parts)
    else:
        tier = "none"
        banner = "🔴🚨 <b>OUT OF STOCK ON ALL PIN CODES!</b> 🚨🔴"
        summary_line = f"❌ Currently Out of Stock on all <b>{total_checked}/{total_pins}</b> verified PIN code(s)."

    return {
        "tier": tier,
        "banner": banner,
        "summary_line": summary_line,
        "lines_text": "\n".join(lines),
        "in_stock_pins": in_stock_pins,
        "oos_pins": oos_pins,
        "failed_pins": failed_pins,
        "pin_status": pin_status,
        "best_price": best_price or 0.0,
        "best_data": best_data,
    }


# ---------------------------------------------------------
# Command Handlers
# ---------------------------------------------------------

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send welcome message and guide the user on how to track products."""
    user = update.effective_user
    if user:
        database.upsert_user_profile(user.id, getattr(user, "username", "") or "", user.first_name or "")
    name = html.escape(user.first_name) if user and user.first_name else "Shopper"
    user_pin = database.get_user_pincode(user.id) if user else "110001"

    text = (
        f"👋 <b>Welcome to Price Drop Alert Bot, {name}!</b>\n\n"
        "🛍️ Never miss a deal! Send me any product link from <b>14 major platforms</b>, set your desired target price, "
        "and I will notify you when price drops, when out-of-stock items restock, or when new offers and coupons appear!\n\n"
        "⚡ <b>Supported Platforms:</b>\n"
        "• 📦 <b>Amazon India & Global</b> (<code>amazon.in</code>, <code>amzn.to</code>)\n"
        "• 🛍️ <b>Flipkart</b> (<code>flipkart.com</code>, <code>dl.flipkart.com</code>)\n"
        "• 🔴 <b>Myntra</b> (<code>myntra.com</code>)\n"
        "• 🌸 <b>Nykaa & Nykaa Fashion</b> (<code>nykaa.com</code>, <code>nykaafashion.com</code>)\n"
        "• ✨ <b>Tira Beauty</b> (<code>tirabeauty.com</code>)\n"
        "• 🛍️ <b>Meesho</b> (<code>meesho.com</code>)\n"
        "• 👗 <b>Savana</b> (<code>savana.com</code>, <code>sharein.savana.com</code>)\n"
        "• 🟢 <b>JioMart</b> (<code>jiomart.com</code>)\n"
        "• 🔴 <b>Reliance Digital</b> (<code>reliancedigital.in</code>)\n"
        "• ⚪ <b>Croma</b> (<code>croma.com</code>)\n"
        "• 🌌 <b>Samsung India</b> (<code>samsung.com/in</code>)\n"
        "• 🟠 <b>Swiggy Instamart</b> (<code>swiggy.com</code>, <code>instamart.in</code>)\n"
        "• 🟡 <b>Blinkit</b> (<code>blinkit.com</code>)\n"
        "• 🟣 <b>Zepto</b> (<code>zeptonow.com</code>, <code>zepto.com</code>)\n\n"
        f"📍 <b>Active Delivery PIN:</b> <code>{user_pin}</code> (Change with <code>/pincode &lt;PIN&gt;</code>)\n\n"
        "⚡ <b>How to use:</b>\n"
        "1. Simply <b>paste or share any product link</b> into this chat.\n"
        "2. Choose a quick discount button (5%, 10%, 15% drop) or set your own target!\n\n"
        "📋 <b>Commands:</b>\n"
        "• <code>/track &lt;URL&gt; &lt;DESIRED_PRICE&gt;</code> — Track product with target price\n"
        "• <code>/pincode &lt;6-DIGIT-PIN&gt;</code> — Set delivery PIN for local price & stock\n"
        "• <code>/products</code> — View and manage all your tracked items\n"
        "• <code>/offers &lt;NUM or URL&gt;</code> — Check live bank, card & coupon offers\n"
        "• <code>/sellers &lt;NUM or URL&gt;</code> — Check Buy Box & other sellers\n"
        "• <code>/deltrack &lt;NUM&gt;</code> — Stop tracking a product\n"
        "• <code>/cleartrack</code> — Clear all tracked products\n"
        "• <code>/help</code> — Detailed guide & examples"
    )

    keyboard = [
        [
            InlineKeyboardButton("📋 My Tracked Products", callback_data="list_products"),
            InlineKeyboardButton("📍 Set PIN Code", callback_data="pincode_menu"),
        ],
        [
            InlineKeyboardButton("❓ Help & Examples", callback_data="help_menu"),
        ]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send detailed help and usage guide."""
    text = (
        "📚 <b>Price Drop Tracker Guide</b>\n\n"
        "🛒 <b>Tracking an Item:</b>\n"
        "<b>Method 1 (Fastest):</b>\n"
        "Just copy any product link from Amazon, Flipkart, Myntra, Nykaa, Tira, Meesho, JioMart, Reliance Digital, Croma, or Samsung and paste it into this chat! "
        "The bot will automatically fetch the item and let you pick your target price.\n\n"
        "<b>Method 2 (Command):</b>\n"
        "<code>/track &lt;PRODUCT_LINK&gt; &lt;DESIRED_PRICE&gt;</code>\n\n"
        "📍 <b>Delivery PIN Code (Localized Prices & Stock):</b>\n"
        "• <code>/pincode &lt;6_DIGIT_PIN&gt;</code> — Set your delivery PIN (e.g. <code>/pincode 110001</code>)\n"
        "• <code>/pincode</code> — View your active PIN & pick metro quick presets\n\n"
        "⚡ <b>Examples across platforms:</b>\n"
        "• <code>/track https://www.amazon.in/dp/B09G9BL5CP 75000</code>\n"
        "• <code>/track https://www.flipkart.com/... 55000</code>\n"
        "• <code>/track https://www.myntra.com/.../buy 1100</code>\n"
        "• <code>/track https://www.nykaa.com/.../p/821979 90</code>\n"
        "• <code>/track https://www.tirabeauty.com/product/... 90</code>\n"
        "• <code>/track https://www.meesho.com/.../p/... 450</code>\n"
        "• <code>/track https://www.croma.com/.../p/300652 56000</code>\n"
        "• <code>/track https://www.reliancedigital.in/.../p/493839309 56000</code>\n"
        "• <code>/track https://www.jiomart.com/... 56000</code>\n"
        "• <code>/track https://www.samsung.com/in/... 75000</code>\n\n"
        "📋 <b>Managing Your Products:</b>\n"
        "• <code>/products</code> or <code>/alerts</code> — See all your tracked items\n"
        "• <code>/offers &lt;NUM or URL&gt;</code> — Check live bank, credit card & coupon offers\n"
        "• <code>/sellers &lt;NUM or URL&gt;</code> — Check Buy Box & available sellers\n"
        "• <code>/deltrack &lt;NUM&gt;</code> — Delete a tracked item\n"
        "• <code>/cleartrack</code> — Remove all your tracked items\n\n"
        "🚨 <b>The 4 Automatic Alert Triggers:</b>\n"
        "1. 📉 <b>Price Drop:</b> Alert when price drops to or below your target\n"
        "2. 🟢 <b>Back-in-Stock:</b> Alert when an out-of-stock item is restocked\n"
        "3. ⚠️ <b>Out-of-Stock:</b> Alert when a monitored item sells out\n"
        "4. 🏷️ <b>Offer Change:</b> Alert when new bank discounts, coupons, or promo deals appear"
    )
    if update.message:
        await update.message.reply_text(text, parse_mode=ParseMode.HTML)
    elif update.callback_query:
        await update.callback_query.message.reply_text(text, parse_mode=ParseMode.HTML)


async def pincode_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """View or update user delivery pincode for accurate localized prices and stock."""
    user = update.effective_user
    if not user:
        return

    # If argument provided: validate and update user's pincode
    if context.args:
        candidate_pin = context.args[0].strip()
        if not re.match(r"^\d{6}$", candidate_pin):
            msg = (
                "❌ <b>Invalid PIN code format!</b>\n\n"
                "Please provide a valid 6-digit Indian PIN code (e.g. <code>/pincode 110001</code>)."
            )
            if update.message:
                await update.message.reply_text(msg, parse_mode=ParseMode.HTML)
            return

        database.set_user_pincode(user.id, candidate_pin)
        confirm_text = (
            f"📍 <b>Delivery PIN code updated to <code>{candidate_pin}</code>!</b>\n\n"
            f"All future price checks, stock verification, and alerts will check prices for PIN code <b>{candidate_pin}</b>."
        )
        if update.message:
            await update.message.reply_text(confirm_text, parse_mode=ParseMode.HTML)
        elif update.callback_query:
            await update.callback_query.message.reply_text(confirm_text, parse_mode=ParseMode.HTML)
        return

    # If no argument: display current pincode and quick selection menu
    current_pin = database.get_user_pincode(user.id)
    text = (
        f"📍 <b>Your Current Delivery PIN Code:</b> <code>{current_pin}</code>\n\n"
        "Stores like Reliance Digital, Croma, JioMart, and Flipkart display live stock and pricing based on your delivery PIN code.\n\n"
        "⚡ <b>How to update:</b>\n"
        "• Type: <code>/pincode &lt;YOUR_6_DIGIT_PIN&gt;</code>\n"
        "  <i>Example: <code>/pincode 110001</code></i>\n\n"
        "Or tap one of the quick metro presets below:"
    )

    keyboard = [
        [
            InlineKeyboardButton("🏛️ Delhi (110001)", callback_data="pin_110001"),
            InlineKeyboardButton("🌊 Mumbai (400001)", callback_data="pin_400001"),
        ],
        [
            InlineKeyboardButton("💻 Bangalore (560001)", callback_data="pin_560001"),
            InlineKeyboardButton("🌉 Kolkata (700001)", callback_data="pin_700001"),
        ],
        [
            InlineKeyboardButton("🏖️ Chennai (600001)", callback_data="pin_600001"),
            InlineKeyboardButton("🏰 Hyderabad (500001)", callback_data="pin_500001"),
        ],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    if update.message:
        await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
    elif update.callback_query:
        await update.callback_query.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)


async def track_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Track a product from any of the 6 platforms at a specified target price."""
    user = update.effective_user
    chat_id = update.effective_chat.id
    if user:
        database.upsert_user_profile(user.id, getattr(user, "username", "") or "", user.first_name or "")

    if not context.args or len(context.args) < 2:
        await update.message.reply_text(
            "⚠️ <b>Invalid Format!</b>\n\n"
            "Usage: <code>/track &lt;PRODUCT_URL&gt; &lt;DESIRED_PRICE&gt;</code>\n"
            "Example: <code>/track https://www.flipkart.com/... 55000</code>\n"
            "Example: <code>/track https://www.amazon.in/... 75000</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    # Flexible parsing: identify URL and numeric price regardless of argument order
    url = None
    target_price = None

    for arg in context.args:
        arg_clean = arg.strip()
        if (
            arg_clean.startswith(("http://", "https://"))
            or product_service.detect_platform(arg_clean) != "Unknown"
        ):
            url = product_service.clean_url_from_text(arg_clean)
        else:
            try:
                val = clean_price_input(arg_clean)
                target_price = val
            except Exception:
                pass

    if not url or target_price is None:
        await update.message.reply_text(
            "⚠️ <b>Could not recognize URL or target price!</b>\n\n"
            "Please provide both the product link and target price number.\n"
            "Example: <code>/track https://www.amazon.in/... 75000</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    user_pin = database.get_user_pincode(user.id)
    loading_msg = await update.message.reply_text(f"🔍 Fetching details for PIN <code>{user_pin}</code>... Please wait a moment.", parse_mode=ParseMode.HTML)

    # Run scraper in thread pool to prevent blocking asyncio event loop
    product = await run_blocking(product_service.fetch_product, url, user_pin, True)
    if not product:
        await loading_msg.edit_text(
            "❌ <b>Could not extract details from this link.</b>\n\n"
            "⚠️ <i>Common reasons:</i>\n"
            "• The item is currently <b>out of stock</b> or unavailable.\n"
            "• The link is a search results page rather than an individual product page.\n"
            "• Make sure you copy the link directly from the product page.",
            parse_mode=ParseMode.HTML,
        )
        return

    curr_price = product.get("price") or 0.0
    currency = product.get("currency", "₹")
    platform = product["platform"]
    in_stock = product.get("in_stock", True)

    allowed, active_cnt, max_allowed, plan_name = database.can_user_track_more(
        user.id, item_id=product["item_id"], platform=platform
    )
    if not allowed:
        await loading_msg.edit_text(
            f"🚫 <b>Tracking Limit Reached ({active_cnt}/{max_allowed})</b>\n\n"
            f"Your <b>{plan_name.upper()}</b> plan allows up to <b>{max_allowed}</b> active tracked products.\n"
            f"Stop tracking an older item via <code>/mytracks</code> or ask the admin to upgrade your account to <b>VIP</b>!",
            parse_mode=ParseMode.HTML,
        )
        return

    if in_stock and curr_price > 0 and target_price >= curr_price:
        await loading_msg.edit_text(
            f"⚠️ Target price ({currency}{target_price:,.2f}) is already higher than or equal to the "
            f"current price ({currency}{curr_price:,.2f}).\n"
            "Please specify a lower target price to get alerted on a price drop!"
        )
        return

    savings = (curr_price - target_price) if (in_stock and curr_price > target_price) else 0.0
    savings_pct = (savings / curr_price * 100) if (curr_price > 0 and savings > 0) else 0.0

    # Save to database
    product_id = database.add_tracked_product(
        user_id=user.id,
        chat_id=chat_id,
        platform=platform,
        item_id=product["item_id"],
        title=product["title"],
        url=product["url"],
        image_url=product.get("image_url"),
        target_price=target_price,
        current_price=curr_price,
        currency=currency,
        pincode=user_pin,
        is_in_stock=in_stock,
        offers=product.get("offers"),
        sellers=product.get("sellers"),
    )

    title_escaped = html.escape(product["title"][:75])
    badge_escaped = html.escape(product.get("platform_badge", platform))
    offers_block = format_offers_block(product.get("offers"))

    user_prods = database.get_user_products(user.id)
    item_num = next((i for i, item in enumerate(user_prods, 1) if item["id"] == product_id), len(user_prods))

    if not in_stock:
        caption = (
            f"🔔 <b>Out-of-Stock Item Tracked!</b> (Item #{item_num} in your list)\n"
            f"━━━━━━━━━━━━━━━━━━━\n"
            f"🏷️ <b>Platform:</b> <code>{badge_escaped}</code>\n"
            f"📦 <b>{title_escaped}...</b>\n\n"
            f"❌ <b>Stock Status:</b> <code>Currently Out of Stock</code>\n"
            f"🎯 <b>Target Price:</b> <code>{currency}{target_price:,.2f}</code>\n"
            f"📍 <b>Delivery PIN:</b> <code>{user_pin}</code>\n"
            f"━━━━━━━━━━━━━━━━━━━\n"
            f"🔔 I am actively monitoring restocks and will alert you the moment this item is Back in Stock!"
        )
    else:
        caption = (
            f"✅ <b>Product Successfully Tracked!</b> (Item #{item_num} in your list)\n"
            f"━━━━━━━━━━━━━━━━━━━\n"
            f"🏷️ <b>Platform:</b> <code>{badge_escaped}</code>\n"
            f"📦 <b>{title_escaped}...</b>\n\n"
            f"💰 <b>Current Price:</b> <code>{currency}{curr_price:,.2f}</code>\n"
            f"🎯 <b>Target Price:</b> <code>{currency}{target_price:,.2f}</code>\n"
            f"📉 <b>Target Savings:</b> <code>{currency}{savings:,.2f} ({savings_pct:.1f}% OFF)</code>\n"
            f"📍 <b>Delivery PIN:</b> <code>{user_pin}</code>\n"
            f"{offers_block}"
            f"━━━━━━━━━━━━━━━━━━━\n"
            f"🔔 I am actively monitoring this item and will alert you the moment the price drops!"
        )

    keyboard = [
        [
            InlineKeyboardButton(f"🛒 View on {platform}", url=product["url"]),
            InlineKeyboardButton("❌ Stop Tracking", callback_data=f"del_{product_id}"),
        ],
        [
            InlineKeyboardButton("📋 View All Products", callback_data="list_products"),
        ]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    try:
        await loading_msg.delete()
    except Exception:
        pass

    if product.get("image_url"):
        try:
            await update.message.reply_photo(
                photo=product["image_url"],
                caption=safe_caption(caption),
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
            )
            if len(caption) > 1000 and offers_block:
                await update.message.reply_text(offers_block.strip()[:4090], parse_mode=ParseMode.HTML)
            await send_pincode_followup(update.message, product_id, product["title"], user_pin)
            return
        except Exception as e:
            logger.debug(f"Could not send photo, falling back to text: {e}")

    await update.message.reply_text(caption[:4090], parse_mode=ParseMode.HTML, reply_markup=reply_markup)
    await send_pincode_followup(update.message, product_id, product["title"], user_pin)


async def list_products_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """List all tracked products for the user."""
    user = update.effective_user
    products = database.get_user_products(user.id)

    if not products:
        text = (
            "📭 <b>You are not tracking any products yet.</b>\n\n"
            "Paste any product link in this chat or use:\n"
            "<code>/track &lt;PRODUCT_URL&gt; &lt;TARGET_PRICE&gt;</code>"
        )
        if update.message:
            await update.message.reply_text(text, parse_mode=ParseMode.HTML)
        elif update.callback_query:
            await update.callback_query.message.reply_text(text, parse_mode=ParseMode.HTML)
        return

    text = f"📋 <b>Your Tracked Products ({len(products)}):</b>\n━━━━━━━━━━━━━━━━━━━\n\n"
    keyboard = []

    icons = {
        "Amazon": "📦",
        "Flipkart": "🛍️",
        "JioMart": "🟢",
        "RelianceDigital": "🔴",
        "Croma": "⚪",
        "Samsung": "🌌",
        "Myntra": "🔴",
        "Nykaa": "🌸",
        "Tira": "✨",
        "Meesho": "🛍️",
        "Savana": "👗",
        "Swiggy": "🟠",
        "Blinkit": "🟡",
        "Zepto": "🟣",
    }

    chunks = []
    current_text = f"📋 <b>Your Tracked Products ({len(products)}):</b>\n━━━━━━━━━━━━━━━━━━━\n\n"
    current_keyboard = []

    for num, p in enumerate(products, 1):
        platform_icon = icons.get(p.get("platform"), "🏷️")
        p_title = html.escape(p["title"][:38])
        safe_url = html.escape(p["url"])
        p_pins = p.get("pincodes") or database.parse_pincodes(p.get("pincode")) or ["110001"]
        p_pin = ", ".join(p_pins)
        is_stock = p.get("is_in_stock", 1)

        if not is_stock:
            stock_badge = "❌ <b>Out of Stock</b> (Monitoring Restock 🔔)"
            entry = (
                f"• <b>#{num}:</b> {platform_icon} <a href=\"{safe_url}\">{p_title}...</a>\n"
                f"  {stock_badge} (📍 <code>{p_pin}</code>)\n\n"
            )
        else:
            savings = p["current_price"] - p["target_price"]
            curr_str = f"{p['currency']}{p['current_price']:,.2f}"
            target_str = f"{p['currency']}{p['target_price']:,.2f}"
            entry = (
                f"• <b>#{num}:</b> {platform_icon} <a href=\"{safe_url}\">{p_title}...</a>\n"
                f"  💰 Current: <code>{curr_str}</code> ➔ Target: <code>{target_str}</code> (📍 <code>{p_pin}</code>)\n"
                f"  <i>Needs {p['currency']}{savings:,.2f} drop</i>\n\n"
            )
        buttons = [
            InlineKeyboardButton(f"🛒 #{num} View", url=p["url"]),
            InlineKeyboardButton(f"💳 #{num} Offers", callback_data=f"offers_{p['id']}"),
            InlineKeyboardButton(f"🏬 #{num} Sellers", callback_data=f"sellers_{p['id']}"),
            InlineKeyboardButton(f"📍 #{num} PINs", callback_data=f"prodpin_{p['id']}_menu"),
            InlineKeyboardButton(f"❌ Stop #{num}", callback_data=f"del_{p['id']}"),
        ]

        if len(current_text) + len(entry) > 3500 or len(current_keyboard) >= 20:
            chunks.append((current_text, current_keyboard))
            current_text = "📋 <b>Continued Tracked Products:</b>\n━━━━━━━━━━━━━━━━━━━\n\n" + entry
            current_keyboard = [buttons]
        else:
            current_text += entry
            current_keyboard.append(buttons)

    if current_text:
        current_keyboard.append([
            InlineKeyboardButton("📍 Delivery PIN Code", callback_data="pincode_menu"),
            InlineKeyboardButton("🗑️ Clear All Items", callback_data="clear_all"),
        ])
        chunks.append((current_text, current_keyboard))

    for idx, (chunk_text, chunk_kb) in enumerate(chunks):
        reply_markup = InlineKeyboardMarkup(chunk_kb)
        if update.message:
            await update.message.reply_text(chunk_text, parse_mode=ParseMode.HTML, reply_markup=reply_markup, disable_web_page_preview=True)
        elif update.callback_query:
            await update.callback_query.message.reply_text(chunk_text, parse_mode=ParseMode.HTML, reply_markup=reply_markup, disable_web_page_preview=True)


async def offers_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Check live bank, credit card, cashback, and coupon offers for a tracked item number or product URL."""
    user = update.effective_user
    if not user or not update.message:
        return

    user_pin = database.get_user_pincode(user.id)

    if not context.args:
        user_products = database.get_user_products(user.id)
        if user_products:
            keyboard = [
                [
                    InlineKeyboardButton(
                        f"💳 #{num}: {p['title'][:32]}...",
                        callback_data=f"offers_{p['id']}",
                    )
                ]
                for num, p in enumerate(user_products[:10], 1)
            ]
            await update.message.reply_text(
                "💳 <b>Check Live Bank & Card Offers</b>\n\n"
                "Tap a tracked product below, or use:\n"
                "• <code>/offers 1</code> — Offers for item #1 in your <code>/products</code> list\n"
                "• <code>/offers &lt;product_link&gt;</code> — Offers for any link",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(keyboard),
            )
        else:
            await update.message.reply_text(
                "💳 <b>Check Live Bank & Card Offers</b>\n\n"
                "Usage:\n"
                "• <code>/offers &lt;product_link&gt;</code> — Check offers for any product link\n"
                "• <code>/offers 1</code> — Check offers for item #1 in your <code>/products</code> list",
                parse_mode=ParseMode.HTML,
            )
        return

    raw_arg = " ".join(context.args).strip()
    target_url = None
    target_pin = user_pin

    num_candidate = context.args[0].replace("#", "").strip()
    if len(context.args) == 1 and num_candidate.isdigit():
        req_num = int(num_candidate)
        user_products = database.get_user_products(user.id)
        target_prod = None
        if 1 <= req_num <= len(user_products):
            target_prod = user_products[req_num - 1]
        else:
            for p in user_products:
                if p["id"] == req_num:
                    target_prod = p
                    break
        if not target_prod:
            await update.message.reply_text(
                f"❌ Product <code>#{req_num}</code> not found in your tracking list. Check <code>/products</code>.",
                parse_mode=ParseMode.HTML,
            )
            return
        target_url = target_prod["url"]
        target_pin = target_prod.get("pincode") or user_pin
    else:
        target_url = raw_arg

    loading = await update.message.reply_text(
        f"🔍 Fetching live bank & card offers (📍 PIN: <code>{target_pin}</code>)...",
        parse_mode=ParseMode.HTML,
    )
    product = await run_blocking(product_service.fetch_product, target_url, target_pin)
    if not product:
        await loading.edit_text(
            "❌ Could not fetch live details/offers for this product link right now. Please try again shortly.",
            parse_mode=ParseMode.HTML,
        )
        return

    text, reply_markup = build_offers_message(product, target_pin)
    await loading.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)


async def sellers_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Check primary Buy Box seller and available other sellers for a tracked item number or product URL."""
    user = update.effective_user
    if not user or not update.message:
        return

    user_pin = database.get_user_pincode(user.id)

    if not context.args:
        user_products = database.get_user_products(user.id)
        if user_products:
            keyboard = [
                [
                    InlineKeyboardButton(
                        f"🏬 #{num}: {p['title'][:32]}...",
                        callback_data=f"sellers_{p['id']}",
                    )
                ]
                for num, p in enumerate(user_products[:10], 1)
            ]
            await update.message.reply_text(
                "🏬 <b>Check Product Sellers</b>\n\n"
                "Tap a tracked product below, or use:\n"
                "• <code>/sellers 1</code> — Sellers for item #1 in your <code>/products</code> list\n"
                "• <code>/sellers &lt;product_link&gt;</code> — Sellers for any link",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(keyboard),
            )
        else:
            await update.message.reply_text(
                "🏬 <b>Check Product Sellers</b>\n\n"
                "Usage:\n"
                "• <code>/sellers &lt;product_link&gt;</code> — Check sellers for any product link\n"
                "• <code>/sellers 1</code> — Check sellers for item #1 in your <code>/products</code> list",
                parse_mode=ParseMode.HTML,
            )
        return

    raw_arg = " ".join(context.args).strip()
    target_url = None
    target_pin = user_pin

    num_candidate = context.args[0].replace("#", "").strip()
    if len(context.args) == 1 and num_candidate.isdigit():
        req_num = int(num_candidate)
        user_products = database.get_user_products(user.id)
        target_prod = None
        if 1 <= req_num <= len(user_products):
            target_prod = user_products[req_num - 1]
        else:
            for p in user_products:
                if p["id"] == req_num:
                    target_prod = p
                    break
        if not target_prod:
            await update.message.reply_text(
                f"❌ Product <code>#{req_num}</code> not found in your tracking list. Check <code>/products</code>.",
                parse_mode=ParseMode.HTML,
            )
            return
        target_url = target_prod["url"]
        target_pin = target_prod.get("pincode") or user_pin
    else:
        target_url = raw_arg

    loading = await update.message.reply_text(
        f"🔍 Fetching seller details (📍 PIN: <code>{target_pin}</code>)...",
        parse_mode=ParseMode.HTML,
    )
    seller_data = await run_blocking(product_service.fetch_sellers, target_url, target_pin)
    if not seller_data:
        await loading.edit_text(
            "❌ Could not fetch seller details for this product link right now. Please try again shortly.",
            parse_mode=ParseMode.HTML,
        )
        return

    text, reply_markup = build_sellers_message(seller_data, target_pin)
    await loading.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)


async def deltrack_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Delete a tracked product by its personal list number (e.g. /deltrack 1) or ID."""
    user = update.effective_user
    if not context.args:
        await update.message.reply_text("⚠️ Usage: <code>/deltrack &lt;number&gt;</code>\nExample: <code>/deltrack 1</code> (removes #1 from your <code>/products</code> list).", parse_mode=ParseMode.HTML)
        return

    try:
        req_num = int(context.args[0].replace("#", ""))
    except ValueError:
        await update.message.reply_text("❌ Product number must be a number (e.g. <code>/deltrack 1</code>).", parse_mode=ParseMode.HTML)
        return

    user_products = database.get_user_products(user.id)
    target_id = None
    target_title = None

    # Check 1-based index in user's active list
    if 1 <= req_num <= len(user_products):
        target_prod = user_products[req_num - 1]
        target_id = target_prod["id"]
        target_title = target_prod["title"]
    else:
        # Fallback to direct DB id if user supplied an exact database ID
        for p in user_products:
            if p["id"] == req_num:
                target_id = p["id"]
                target_title = p["title"]
                break

    if target_id is None:
        await update.message.reply_text(f"❌ Product <code>#{req_num}</code> not found in your tracking list.", parse_mode=ParseMode.HTML)
        return

    success = database.delete_tracked_product(target_id, user_id=user.id)
    if success:
        short_title = html.escape(target_title[:45]) if target_title else f"#{req_num}"
        await update.message.reply_text(f"✅ Stopped tracking <b>{short_title}...</b>", parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text(f"❌ Could not remove product <code>#{req_num}</code>.", parse_mode=ParseMode.HTML)


async def cleartrack_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Clear all active tracked products for user."""
    user = update.effective_user
    count = database.clear_user_products(user.id)
    await update.message.reply_text(f"🗑️ Cleared all {count} tracked product(s).")


# ---------------------------------------------------------
# Natural Message Handler: Direct Link Pasted
# ---------------------------------------------------------

async def handle_url_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle pending custom PIN replies or detect pasted product links."""
    if not update.message or not update.message.text:
        return

    raw_text = update.message.text.strip()
    user = update.effective_user
    if user:
        database.upsert_user_profile(user.id, getattr(user, "username", "") or "", user.first_name or "")

    # 1. Check if user is replying to a Custom PIN Count prompt
    awaiting_count = context.user_data.get("awaiting_pin_count")
    if awaiting_count and user:
        if raw_text.lower() == "cancel":
            context.user_data.pop("awaiting_pin_count", None)
            await update.message.reply_text("❌ Cancelled. Keeping the existing PIN(s).", parse_mode=ParseMode.HTML)
            return
        if product_service.detect_platform(raw_text) != "Unknown":
            context.user_data.pop("awaiting_pin_count", None)
        else:
            if not raw_text.isdigit() or not (1 <= int(raw_text) <= 10):
                await update.message.reply_text(
                    "❌ Please enter a valid number between <code>1</code> and <code>10</code> (e.g. <code>4</code>), or type <code>cancel</code>.",
                    parse_mode=ParseMode.HTML,
                )
                return
            count = int(raw_text)
            prod_id = awaiting_count["product_id"]
            context.user_data.pop("awaiting_pin_count", None)
            prod_row = database.get_product_by_id(prod_id, user_id=user.id)
            if not prod_row:
                await update.message.reply_text("❌ Product is no longer in your tracking list.", parse_mode=ParseMode.HTML)
                return
            context.user_data["pin_wizard"] = {
                "product_id": prod_id,
                "user_id": user.id,
                "target_count": count,
                "pins": [],
            }
            text, reply_markup = build_pin_step_prompt(prod_id, prod_row["title"], count, [])
            await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
            return

    # 2. Check if user is replying to a Custom PIN prompt for a specific product
    awaiting = context.user_data.get("awaiting_custom_pin")
    if awaiting and user:
        if raw_text.lower() == "cancel":
            context.user_data.pop("awaiting_custom_pin", None)
            await update.message.reply_text("❌ Custom PIN update cancelled. Keeping the existing PIN(s).", parse_mode=ParseMode.HTML)
            return
        if product_service.detect_platform(raw_text) != "Unknown":
            # User pasted a new product link instead; clear custom PIN prompt and proceed normally
            context.user_data.pop("awaiting_custom_pin", None)
        else:
            entered_pins = database.parse_pincodes(raw_text)
            if not entered_pins:
                await update.message.reply_text(
                    "❌ <b>Invalid PIN code!</b>\n\n"
                    "Please enter one or more valid <b>6-digit</b> Indian PIN codes (e.g. <code>110001</code> or <code>110001, 560001</code>), or type <code>cancel</code>.",
                    parse_mode=ParseMode.HTML,
                )
                return

            prod_id = awaiting["product_id"]
            prod_row = database.get_product_by_id(prod_id, user_id=user.id)
            if not prod_row:
                context.user_data.pop("awaiting_custom_pin", None)
                await update.message.reply_text("❌ Product is no longer in your tracking list.", parse_mode=ParseMode.HTML)
                return

            context.user_data.pop("awaiting_custom_pin", None)
            wizard = context.user_data.get("pin_wizard")
            if wizard and wizard.get("product_id") == prod_id:
                await advance_pin_wizard(update.message, context, prod_row, entered_pins)
                return

            existing_pins = prod_row.get("pincodes") or []
            merged_pins = database.parse_pincodes(existing_pins + entered_pins)
            updated = database.update_product_pincode(prod_id, merged_pins, user_id=user.id)
            if updated:
                pins_str = ", ".join(f"<code>{p}</code>" for p in merged_pins)
                kb = InlineKeyboardMarkup([
                    [
                        InlineKeyboardButton("🔍 Check Availability Now", callback_data=f"prodpin_{prod_id}_done"),
                        InlineKeyboardButton("📍 Edit PINs", callback_data=f"prodpin_{prod_id}_menu"),
                    ]
                ])
                await update.message.reply_text(
                    f"✅ <b>Custom PIN(s) added!</b>\n"
                    f"📍 Active PIN(s) for this product: {pins_str}\n\n"
                    f"Tap <b>🔍 Check Availability Now</b> to check stock across all PINs, or add more PINs.",
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb,
                )
            else:
                await update.message.reply_text("❌ Product is no longer in your tracking list.", parse_mode=ParseMode.HTML)
            return

    platform = product_service.detect_platform(raw_text)
    if platform == "Unknown":
        return

    user = update.effective_user
    user_pin = database.get_user_pincode(user.id) if user else "110001"
    loading = await update.message.reply_text(f"🔎 {platform} link detected! Checking live price for PIN <code>{user_pin}</code>...", parse_mode=ParseMode.HTML)

    # Run scraper in thread pool with full seller pricing enabled for default preview card
    product = await run_blocking(product_service.fetch_product, raw_text, user_pin, True)
    if not product:
        await loading.edit_text(
            f"❌ <b>Could not extract details from this {platform} link.</b>\n\n"
            "⚠️ <i>Please check:</i>\n"
            "1. Is the product currently <b>in stock</b>?\n"
            "2. Did you share an individual product link (not a search or category list)?\n"
            "3. Try sending the link with <code>/track &lt;LINK&gt; &lt;TARGET_PRICE&gt;</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    # Persist pending product in SQLite database so button clicks survive bot restarts!
    cb_id = make_callback_key(product["item_id"])
    database.save_pending_product(product)
    if cb_id != product["item_id"]:
        database.save_pending_product({**product, "item_id": cb_id})

    in_stock = product.get("in_stock", True)
    curr_price = product.get("price") or 0.0
    currency = product.get("currency", "₹")

    title_escaped = html.escape(product["title"][:75])
    badge_escaped = html.escape(product.get("platform_badge", platform))
    url_escaped = html.escape(product["url"])
    offers_block = format_offers_block(product.get("offers"))
    sellers_block = format_sellers_block(product.get("sellers"), product.get("seller"))

    # Store in memory for instant access
    context.user_data[f"prod_{cb_id}"] = product

    if not in_stock:
        caption = (
            f"{badge_escaped} <b>{title_escaped}...</b>\n"
            f"━━━━━━━━━━━━━━━━━━━\n"
            f"❌ <b>Stock Status:</b> <code>Currently Out of Stock</code>\n"
            f"📍 <b>Delivery PIN:</b> <code>{user_pin}</code> (Change with <code>/pincode</code>)\n"
            f"{sellers_block}"
            f"{offers_block}\n"
            f"🔔 This item is currently unavailable. Click below to get an instant <b>Back-in-Stock Restock Alert</b> the moment it's available, or track a target price with <code>/track {url_escaped} &lt;price&gt;</code>."
        )
        keyboard = [
            [
                InlineKeyboardButton("🔔 Notify when Back in Stock", callback_data=f"restock_{cb_id}"),
            ],
            [
                InlineKeyboardButton(f"🛒 View on {product['platform']}", url=product["url"]),
            ]
        ]
    else:
        p5 = round(curr_price * 0.95, 2)
        p10 = round(curr_price * 0.90, 2)
        p15 = round(curr_price * 0.85, 2)

        caption = (
            f"{badge_escaped} <b>{title_escaped}...</b>\n"
            f"━━━━━━━━━━━━━━━━━━━\n"
            f"💰 <b>Current Price:</b> <code>{currency}{curr_price:,.2f}</code>\n"
            f"📍 <b>Delivery PIN:</b> <code>{user_pin}</code> (Change with <code>/pincode</code>)\n"
            f"{sellers_block}"
            f"{offers_block}\n"
            f"🎯 <b>Select your desired price drop below:</b> or reply with <code>/track {url_escaped} &lt;price&gt;</code>"
        )
        keyboard = [
            [
                InlineKeyboardButton(f"🔔 5% Drop ({currency}{p5:,.0f})", callback_data=f"set_{cb_id}_{p5}"),
                InlineKeyboardButton(f"🔔 10% Drop ({currency}{p10:,.0f})", callback_data=f"set_{cb_id}_{p10}"),
            ],
            [
                InlineKeyboardButton(f"🔥 15% Drop ({currency}{p15:,.0f})", callback_data=f"set_{cb_id}_{p15}"),
                InlineKeyboardButton(f"🛒 View on {product['platform']}", url=product["url"]),
            ]
        ]

    reply_markup = InlineKeyboardMarkup(keyboard)

    try:
        await loading.delete()
    except Exception:
        pass

    if product.get("image_url"):
        try:
            await update.message.reply_photo(
                photo=product["image_url"],
                caption=safe_caption(caption),
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
            )
            # If sellers + offers exceeded Telegram's 1024-char photo caption limit, send full details below
            if len(caption) > 1000 and (sellers_block or offers_block):
                full_details = f"{sellers_block}{offers_block}".strip()
                if full_details:
                    await update.message.reply_text(full_details[:4090], parse_mode=ParseMode.HTML)
            return
        except Exception as e:
            logger.debug(f"Could not send photo, falling back to text: {e}")

    await update.message.reply_text(caption[:4090], parse_mode=ParseMode.HTML, reply_markup=reply_markup)


# ---------------------------------------------------------
# Callback Query Handler (Interactive Buttons)
# ---------------------------------------------------------

async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle interactive button clicks."""
    query = update.callback_query
    await query.answer()
    data = query.data

    if data.startswith("restock_"):
        item_id = data[len("restock_"):]
        product = context.user_data.get(f"prod_{item_id}") or database.get_pending_product(item_id)
        if not product:
            await query.message.reply_text("❌ Session expired. Please re-paste the product link.")
            return

        database.upsert_user_profile(
            query.from_user.id,
            getattr(query.from_user, "username", "") or "",
            query.from_user.first_name or "",
        )
        allowed, active_cnt, max_allowed, plan_name = database.can_user_track_more(
            query.from_user.id, item_id=product["item_id"], platform=product["platform"]
        )
        if not allowed:
            await query.message.reply_text(
                f"🚫 <b>Tracking Limit Reached ({active_cnt}/{max_allowed})</b>\n\n"
                f"Your <b>{plan_name.upper()}</b> plan allows up to <b>{max_allowed}</b> active tracked products.\n"
                f"Remove an item via <code>/mytracks</code> or contact admin to upgrade to <b>VIP</b>!",
                parse_mode=ParseMode.HTML,
            )
            return

        user_pin = database.get_user_pincode(query.from_user.id)
        # Add to tracked products with restock-only sentinel and is_in_stock=False
        product_id = database.add_tracked_product(
            user_id=query.from_user.id,
            chat_id=query.message.chat_id,
            platform=product["platform"],
            item_id=product["item_id"],
            title=product["title"],
            url=product["url"],
            image_url=product.get("image_url"),
            target_price=RESTOCK_ONLY_TARGET,
            current_price=product.get("price") or 0.0,
            currency=product.get("currency", "₹"),
            pincode=user_pin,
            is_in_stock=False,
            offers=product.get("offers"),
            sellers=product.get("sellers"),
        )

        title_escaped = html.escape(product["title"][:70])
        badge_escaped = html.escape(product.get("platform_badge", product["platform"]))

        user_prods = database.get_user_products(query.from_user.id)
        item_num = next((i for i, p in enumerate(user_prods, 1) if p["id"] == product_id), len(user_prods))

        confirm = (
            f"🔔 <b>Back-in-Stock Alert Activated!</b> (Item #{item_num} in your list)\n"
            f"━━━━━━━━━━━━━━━━━━━\n"
            f"🏷️ <b>Platform:</b> <code>{badge_escaped}</code>\n"
            f"📦 <b>{title_escaped}...</b>\n\n"
            f"❌ <b>Current Status:</b> <code>Out of Stock</code>\n"
            f"📍 <b>Delivery PIN:</b> <code>{user_pin}</code>\n"
            f"━━━━━━━━━━━━━━━━━━━\n"
            f"⚡ I will immediately notify you the moment this product is Back in Stock!"
        )
        keyboard = [
            [
                InlineKeyboardButton(f"🛒 View on {product['platform']}", url=product["url"]),
                InlineKeyboardButton("❌ Stop Tracking", callback_data=f"del_{product_id}"),
            ],
            [
                InlineKeyboardButton("📋 View All Products", callback_data="list_products"),
            ]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)

        if query.message.photo:
            try:
                await query.edit_message_caption(safe_caption(confirm), parse_mode=ParseMode.HTML, reply_markup=reply_markup)
            except Exception:
                await query.message.reply_text(confirm, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
        else:
            try:
                await query.edit_message_text(confirm, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
            except Exception:
                await query.message.reply_text(confirm, parse_mode=ParseMode.HTML, reply_markup=reply_markup)

        await send_pincode_followup(query.message, product_id, product["title"], user_pin)

    elif data.startswith("set_"):
        rest = data[len("set_"):]
        try:
            item_id, price_str = rest.rsplit("_", 1)
            target_price = float(price_str)
        except ValueError:
            await query.message.reply_text("❌ Invalid button payload. Please re-paste the product link.")
            return

        # Look in memory first, then fallback to database pending_products (survives restarts!)
        product = context.user_data.get(f"prod_{item_id}") or database.get_pending_product(item_id)
        if not product:
            await query.message.reply_text("❌ Session expired. Please re-paste the product link.")
            return

        database.upsert_user_profile(
            query.from_user.id,
            getattr(query.from_user, "username", "") or "",
            query.from_user.first_name or "",
        )
        allowed, active_cnt, max_allowed, plan_name = database.can_user_track_more(
            query.from_user.id, item_id=product["item_id"], platform=product["platform"]
        )
        if not allowed:
            await query.message.reply_text(
                f"🚫 <b>Tracking Limit Reached ({active_cnt}/{max_allowed})</b>\n\n"
                f"Your <b>{plan_name.upper()}</b> plan allows up to <b>{max_allowed}</b> active tracked products.\n"
                f"Remove an item via <code>/mytracks</code> or contact admin to upgrade to <b>VIP</b>!",
                parse_mode=ParseMode.HTML,
            )
            return

        user_pin = database.get_user_pincode(query.from_user.id)
        product_id = database.add_tracked_product(
            user_id=query.from_user.id,
            chat_id=query.message.chat_id,
            platform=product["platform"],
            item_id=product["item_id"],
            title=product["title"],
            url=product["url"],
            image_url=product.get("image_url"),
            target_price=target_price,
            current_price=product["price"],
            currency=product["currency"],
            pincode=user_pin,
            is_in_stock=product.get("in_stock", True),
            offers=product.get("offers"),
            sellers=product.get("sellers"),
        )

        title_escaped = html.escape(product["title"][:70])
        badge_escaped = html.escape(product.get("platform_badge", product["platform"]))

        user_prods = database.get_user_products(query.from_user.id)
        item_num = next((i for i, p in enumerate(user_prods, 1) if p["id"] == product_id), len(user_prods))

        confirm = (
            f"✅ <b>Tracking Alert Activated!</b> (Item #{item_num} in your list)\n"
            f"━━━━━━━━━━━━━━━━━━━\n"
            f"🏷️ <b>Platform:</b> <code>{badge_escaped}</code>\n"
            f"📦 <b>{title_escaped}...</b>\n\n"
            f"💰 <b>Current Price:</b> <code>{product['currency']}{product['price']:,.2f}</code>\n"
            f"🎯 <b>Target Price:</b> <code>{product['currency']}{target_price:,.2f}</code>\n"
            f"📍 <b>Delivery PIN:</b> <code>{user_pin}</code>\n"
            f"━━━━━━━━━━━━━━━━━━━\n"
            f"🔔 I will notify you the moment the price drops to or below your target!"
        )
        if query.message.photo:
            try:
                await query.edit_message_caption(safe_caption(confirm), parse_mode=ParseMode.HTML)
            except Exception:
                await query.message.reply_text(confirm, parse_mode=ParseMode.HTML)
        else:
            try:
                await query.edit_message_text(confirm, parse_mode=ParseMode.HTML)
            except Exception:
                await query.message.reply_text(confirm, parse_mode=ParseMode.HTML)

        await send_pincode_followup(query.message, product_id, product["title"], user_pin)

    elif data.startswith("pincount_"):
        rest = data[len("pincount_"):]
        try:
            prod_id_str, choice = rest.rsplit("_", 1)
            product_id = int(prod_id_str)
        except ValueError:
            return

        prod_row = database.get_product_by_id(product_id, user_id=query.from_user.id)
        if not prod_row:
            await query.message.reply_text("❌ Product is no longer in your tracking list.", parse_mode=ParseMode.HTML)
            return

        if choice == "custom":
            context.user_data["awaiting_pin_count"] = {
                "product_id": product_id,
                "user_id": query.from_user.id,
            }
            await query.message.reply_text(
                "🔢 <b>How many PIN codes do you want to track?</b>\n\n"
                "Reply with a number between <code>1</code> and <code>10</code> (e.g. <code>4</code>), or type <code>cancel</code>.",
                parse_mode=ParseMode.HTML,
                reply_markup=ForceReply(selective=True, input_field_placeholder="Enter count (e.g. 4)"),
            )
            return

        if not choice.isdigit() or not (1 <= int(choice) <= 10):
            return

        count = int(choice)
        context.user_data["pin_wizard"] = {
            "product_id": product_id,
            "user_id": query.from_user.id,
            "target_count": count,
            "pins": [],
        }
        text, reply_markup = build_pin_step_prompt(product_id, prod_row["title"], count, [])
        try:
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
        except Exception:
            await query.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)

    elif data.startswith("prodpin_"):
        rest = data[len("prodpin_"):]
        try:
            prod_id_str, choice = rest.rsplit("_", 1)
            product_id = int(prod_id_str)
        except ValueError:
            return

        prod_row = database.get_product_by_id(product_id, user_id=query.from_user.id)
        if not prod_row:
            await query.message.reply_text("❌ Product is no longer in your tracking list.", parse_mode=ParseMode.HTML)
            return

        if choice == "menu":
            context.user_data.pop("pin_wizard", None)
            text, reply_markup = build_pincode_selector(product_id, prod_row["title"], prod_row.get("pincodes") or [])
            await query.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
            return

        if choice == "custom":
            context.user_data["awaiting_custom_pin"] = {
                "product_id": product_id,
                "user_id": query.from_user.id,
            }
            wizard = context.user_data.get("pin_wizard")
            if wizard and wizard.get("product_id") == product_id:
                step_num = min(len(wizard.get("pins") or []) + 1, wizard.get("target_count") or 1)
                prompt_msg = (
                    f"✏️ <b>Enter Custom PIN Code ({step_num} of {wizard['target_count']})</b>\n\n"
                    f"Reply with a <b>6-digit PIN code</b> (e.g. <code>110001</code>) or type <code>cancel</code>."
                )
            else:
                prompt_msg = (
                    "✏️ <b>Enter Custom Delivery PIN Code(s)</b>\n\n"
                    "Reply with one or more <b>6-digit PIN codes</b> separated by comma or space "
                    "(e.g. <code>110001</code> or <code>110001, 560001</code>), or type <code>cancel</code>."
                )
            await query.message.reply_text(
                prompt_msg,
                parse_mode=ParseMode.HTML,
                reply_markup=ForceReply(selective=True, input_field_placeholder="e.g. 110001"),
            )
            return

        if choice == "done":
            pins = prod_row.get("pincodes") or [database.DEFAULT_PINCODE]
            await run_multi_pincode_check_and_reply(query.message, prod_row, pins)
            return

        if not re.match(r"^\d{6}$", choice):
            return

        wizard = context.user_data.get("pin_wizard")
        if wizard and wizard.get("product_id") == product_id:
            if choice in (wizard.get("pins") or []):
                await query.answer(f"PIN {choice} already selected! Pick another or tap Enter Custom PIN.", show_alert=True)
                return
            await advance_pin_wizard(query.message, context, prod_row, [choice], edit_query=query)
            return

        current_pins = prod_row.get("pincodes") or []
        if choice in current_pins:
            if len(current_pins) > 1:
                new_pins = [p for p in current_pins if p != choice]
            else:
                new_pins = current_pins
        else:
            new_pins = current_pins + [choice]

        database.update_product_pincode(product_id, new_pins, user_id=query.from_user.id)
        if context.user_data.get("awaiting_custom_pin", {}).get("product_id") == product_id:
            context.user_data.pop("awaiting_custom_pin", None)

        text, reply_markup = build_pincode_selector(product_id, prod_row["title"], new_pins)
        try:
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
        except Exception:
            await query.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)

    elif data.startswith("offers_"):
        try:
            product_id = int(data.split("_")[1])
        except ValueError:
            return
        user_products = database.get_user_products(query.from_user.id)
        target_prod = next((p for p in user_products if p["id"] == product_id), None)
        if not target_prod:
            await query.message.reply_text("❌ Product is no longer in your tracking list.", parse_mode=ParseMode.HTML)
            return

        target_pins = target_prod.get("pincodes") or database.parse_pincodes(target_prod.get("pincode"))
        target_pin = target_pins[0] if target_pins else database.get_user_pincode(query.from_user.id)
        loading = await query.message.reply_text(
            f"🔍 Fetching live bank & card offers (📍 PIN: <code>{target_pin}</code>)...",
            parse_mode=ParseMode.HTML,
        )
        live_prod = await run_blocking(product_service.fetch_product, target_prod["url"], target_pin)
        if not live_prod:
            await loading.edit_text(
                "❌ Could not fetch live offers for this product right now. Please try again shortly.",
                parse_mode=ParseMode.HTML,
            )
            return

        text, reply_markup = build_offers_message(live_prod, target_pin)
        await loading.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)

    elif data.startswith("sellers_"):
        try:
            product_id = int(data.split("_")[1])
        except ValueError:
            return
        user_products = database.get_user_products(query.from_user.id)
        target_prod = next((p for p in user_products if p["id"] == product_id), None)
        if not target_prod:
            await query.message.reply_text("❌ Product is no longer in your tracking list.", parse_mode=ParseMode.HTML)
            return

        target_pins = target_prod.get("pincodes") or database.parse_pincodes(target_prod.get("pincode"))
        target_pin = target_pins[0] if target_pins else database.get_user_pincode(query.from_user.id)
        loading = await query.message.reply_text(
            f"🔍 Fetching seller details (📍 PIN: <code>{target_pin}</code>)...",
            parse_mode=ParseMode.HTML,
        )
        seller_data = await run_blocking(product_service.fetch_sellers, target_prod["url"], target_pin)
        if not seller_data:
            await loading.edit_text(
                "❌ Could not fetch seller details for this product right now. Please try again shortly.",
                parse_mode=ParseMode.HTML,
            )
            return

        text, reply_markup = build_sellers_message(seller_data, target_pin)
        await loading.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)

    elif data.startswith("del_"):
        product_id = int(data.split("_")[1])
        success = database.delete_tracked_product(product_id, user_id=query.from_user.id)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        if success:
            await query.message.reply_text("🛑 Tracking stopped for this product.", parse_mode=ParseMode.HTML)
        else:
            await query.message.reply_text("❌ Product was already removed.", parse_mode=ParseMode.HTML)

    elif data.startswith("pin_"):
        new_pin = data.split("_")[1]
        database.set_user_pincode(query.from_user.id, new_pin)
        await query.answer(f"📍 PIN code set to {new_pin}!", show_alert=True)
        confirm_pin = (
            f"✅ <b>Delivery PIN code updated to <code>{new_pin}</code>!</b>\n\n"
            f"All future price checks, stock verification, and alerts will check prices for PIN code <b>{new_pin}</b>."
        )
        try:
            await query.edit_message_text(confirm_pin, parse_mode=ParseMode.HTML)
        except Exception:
            await query.message.reply_text(confirm_pin, parse_mode=ParseMode.HTML)

    elif data == "pincode_menu":
        await pincode_command(update, context)

    elif data == "list_products":
        await list_products_command(update, context)

    elif data == "help_menu":
        await help_command(update, context)

    elif data == "clear_all":
        count = database.clear_user_products(query.from_user.id)
        await query.message.reply_text(f"🗑️ Cleared all {count} tracked product(s).")


# ---------------------------------------------------------
# Background Job: Multi-Platform Price Drop Monitor
# ---------------------------------------------------------

async def send_alert_safely(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    user_id: int,
    text: str,
    image_url: Optional[str],
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    alert_type: str = "info",
    product_id: Optional[int] = None,
    platform: str = "",
    title: str = "",
    disable_web_page_preview: bool = False,
) -> bool:
    """Send alert message/photo to chat, handling flood control/blocks and logging delivery."""
    preview = " ".join(re.sub(r"<[^>]+>", "", text).split())[:220]
    ok = False
    err_msg = ""
    try:
        if image_url:
            await context.bot.send_photo(
                chat_id=chat_id,
                photo=image_url,
                caption=safe_caption(text),
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
            )
        else:
            await context.bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
                disable_web_page_preview=disable_web_page_preview,
            )
        ok = True
    except RetryAfter as flood_err:
        logger.warning(f"Telegram FloodControl: Waiting {flood_err.retry_after}s...")
        await asyncio.sleep(flood_err.retry_after + 1.0)
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
                disable_web_page_preview=disable_web_page_preview,
            )
            ok = True
        except Forbidden as exc:
            err_msg = f"Forbidden: {exc}"
            logger.warning(f"Bot was blocked by chat {chat_id}. Deactivating alerts for user {user_id}.")
            database.clear_user_products(user_id)
        except Exception as exc:
            err_msg = str(exc)
    except Forbidden as exc:
        err_msg = f"Forbidden: {exc}"
        logger.warning(f"Bot was blocked by chat {chat_id}. Deactivating alerts for user {user_id}.")
        database.clear_user_products(user_id)
    except Exception as e:
        logger.debug(f"Photo dispatch failed ({e}), falling back to text: {e}")
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
                disable_web_page_preview=disable_web_page_preview,
            )
            ok = True
        except Forbidden as exc:
            err_msg = f"Forbidden: {exc}"
            logger.warning(f"Bot was blocked by chat {chat_id}. Deactivating alerts for user {user_id}.")
            database.clear_user_products(user_id)
        except Exception as text_e:
            transient_markers = ("connecterror", "readerror", "timedout", "networkerror", "remoteprotocolerror", "timeout")
            err_kind = f"{type(text_e).__name__.lower()} {str(text_e).lower()}"
            if any(m in err_kind for m in transient_markers):
                await asyncio.sleep(1.5)
                try:
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=reply_markup,
                        disable_web_page_preview=disable_web_page_preview,
                    )
                    ok = True
                except Exception as retry_e:
                    err_msg = str(retry_e)
                    logger.error(f"Failed to dispatch text update to chat {chat_id} after retry: {retry_e}")
            else:
                err_msg = str(text_e)
                logger.error(f"Failed to dispatch text update to chat {chat_id}: {text_e}")

    database.log_alert(
        user_id=user_id,
        product_id=product_id,
        alert_type=alert_type,
        platform=platform,
        title=title,
        message_preview=preview,
        delivery_status="sent" if ok else "failed",
        error_text=err_msg,
    )
    return ok


APIFY_PLATFORMS = {"Blinkit", "Zepto", "Swiggy"}


def _confirm_multipin_transition(product_id: int, prev_status: dict, curr_status: dict) -> bool:
    """Require consecutive identical Multi-PIN availability transitions to prevent single-check proxy flaps."""
    if curr_status == prev_status:
        _PENDING_MULTIPIN_STATE.pop(product_id, None)
        return False
    if not prev_status or MULTIPIN_CONFIRM_CHECKS <= 1:
        _PENDING_MULTIPIN_STATE.pop(product_id, None)
        return True
    snap = tuple(sorted((str(k), bool(v)) for k, v in curr_status.items()))
    prev_snap, count = _PENDING_MULTIPIN_STATE.get(product_id, (None, 0))
    new_count = (count + 1) if snap == prev_snap else 1
    _PENDING_MULTIPIN_STATE[product_id] = (snap, new_count)
    if new_count >= MULTIPIN_CONFIRM_CHECKS:
        _PENDING_MULTIPIN_STATE.pop(product_id, None)
        return True
    return False


def _should_send_rate_drop_alert(product_id: int, prev_price: float, new_price: float, target_price: float) -> tuple:
    """Return (True, drop_amt, drop_pct) for meaningful drops above target price (subject to cooldown)."""
    if prev_price <= 0 or new_price <= 0 or prev_price <= new_price:
        return (False, 0.0, 0.0)
    if not is_restock_only(target_price) and new_price <= target_price:
        return (False, 0.0, 0.0)
    drop_amt = prev_price - new_price
    drop_pct = (drop_amt / prev_price) * 100.0
    if drop_amt < PRICE_DROP_ALERT_MIN_INR and drop_pct < PRICE_DROP_ALERT_MIN_PCT:
        return (False, 0.0, 0.0)
    if database.has_recent_alert(product_id, "rate_drop", hours=RATE_DROP_COOLDOWN_HOURS):
        return (False, 0.0, 0.0)
    return (True, drop_amt, drop_pct)


def _build_rate_drop_message(
    badge_escaped: str,
    title_escaped: str,
    currency: str,
    prev_price: float,
    new_price: float,
    target_price: float,
    pin_display: str,
    offers_block: str,
    platform: str,
    prod_url: str,
    product_id: int,
    drop_amt: float,
    drop_pct: float,
) -> tuple:
    """Build Telegram HTML alert + keyboard for meaningful price drops still above target."""
    target_line = (
        "🎯 <b>Alert Type:</b> <code>Back-in-Stock + Rate Drop</code>"
        if is_restock_only(target_price)
        else f"🎯 <b>Your Target:</b> <code>{currency}{target_price:,.2f}</code>"
    )
    text = (
        f"📉🔥 <b>{badge_escaped} PRICE DROP ALERT!</b> 🔥📉\n"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"📦 <b>{title_escaped}...</b>\n\n"
        f"💵 <b>Previous Price:</b> <code>{currency}{prev_price:,.2f}</code>\n"
        f"🔥 <b>New Live Price:</b> <code>{currency}{new_price:,.2f}</code>\n"
        f"💰 <b>Dropped By:</b> <code>{currency}{drop_amt:,.2f} ({drop_pct:.1f}% OFF)</code>\n"
        f"{target_line}\n"
        f"📍 <b>Delivery PIN:</b> <code>{pin_display}</code>\n"
        f"{offers_block}"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"⚡ Tracking remains active until your target price is reached."
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"🛒 Buy Now on {platform}", url=prod_url)],
        [InlineKeyboardButton("🛑 Stop Tracking", callback_data=f"del_{product_id}")],
    ])
    return text, kb


def _is_due_for_apify_check(item: Dict[str, Any], interval_sec: int) -> bool:
    """Return True if an Apify-backed item (Blinkit/Zepto) is due for polling under its separate interval."""
    last_raw = item.get("last_checked_at")
    if not last_raw:
        return True
    txt = str(last_raw).strip()
    try:
        dt = datetime.strptime(txt[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        elapsed = (datetime.now(timezone.utc) - dt).total_seconds()
        return elapsed >= max(60, int(interval_sec))
    except Exception:
        return True


async def check_prices_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Background worker that polls active tracked products for price drops, stock changes,
    multi-pincode availability, and offer updates. Respects runtime pause, interval & Apify budget settings.
    """
    runtime_settings = database.get_all_settings()
    try:
        desired_interval = max(60, int(runtime_settings.get("check_interval") or CHECK_INTERVAL))
    except (TypeError, ValueError):
        desired_interval = CHECK_INTERVAL
    try:
        apify_interval = max(900, int(runtime_settings.get("apify_check_interval") or 21600))
    except (TypeError, ValueError):
        apify_interval = 21600
    try:
        apify_budget = max(0.5, float(runtime_settings.get("apify_monthly_budget") or 4.50))
    except (TypeError, ValueError):
        apify_budget = 4.50

    current_job = getattr(context, "job", None)
    if current_job and getattr(context, "job_queue", None) and current_job.data != desired_interval:
        logger.info(f"Runtime CHECK_INTERVAL changed ({current_job.data}s -> {desired_interval}s). Rescheduling background job.")
        context.job_queue.run_repeating(
            check_prices_job,
            interval=desired_interval,
            first=desired_interval,
            data=desired_interval,
            job_kwargs={"max_instances": 1, "coalesce": True},
        )
        current_job.schedule_removal()

    if str(runtime_settings.get("polling_paused", "0")).strip() in ("1", "true", "True", "yes"):
        logger.info("Background polling is currently PAUSED via Admin Dashboard runtime settings.")
        return

    products = database.get_all_active_products()
    if not products:
        return

    due_products = [
        p for p in products
        if p.get("platform") not in APIFY_PLATFORMS or _is_due_for_apify_check(p, apify_interval)
    ]
    if not due_products:
        logger.debug("No tracked products due for this polling cycle.")
        return

    logger.info(f"Checking prices & stock for {len(due_products)}/{len(products)} due tracked product(s)...")

    # Deduplicate network calls by (platform, item_id, pin) and partition Apify batches
    standard_fetches: Dict[tuple, str] = {}
    apify_groups: Dict[tuple, list] = {}
    apify_seen: set = set()
    for p in due_products:
        plat = p.get("platform", "Unknown")
        item_key = p.get("item_id") or p["url"]
        pins = p.get("pincodes") or database.parse_pincodes(p.get("pincode")) or [database.get_user_pincode(p["user_id"])]
        for pin in pins:
            key = (plat, item_key, pin)
            if plat in APIFY_PLATFORMS:
                if key not in apify_seen:
                    apify_seen.add(key)
                    apify_groups.setdefault((plat, pin), []).append({"item_id": item_key, "url": p["url"]})
            else:
                standard_fetches.setdefault(key, p["url"])

    fetch_cache: Dict[tuple, Optional[dict]] = {}
    for (platform_key, item_key, pin_key), fetch_url in standard_fetches.items():
        try:
            prod_data = await run_blocking(product_service.fetch_product, fetch_url, pin_key)
            fetch_cache[(platform_key, item_key, pin_key)] = prod_data
            await asyncio.sleep(random.uniform(1.5, 3.5))
        except Exception as e:
            logger.error(f"Error checking price for {fetch_url} (PIN {pin_key}): {e}")
            fetch_cache[(platform_key, item_key, pin_key)] = None
            await asyncio.sleep(random.uniform(1.0, 2.0))

    if apify_groups:
        within_budget = await run_blocking(product_service.is_apify_within_budget, apify_budget)
        if not within_budget:
            logger.warning(f"Apify monthly budget guard reached (>= ${apify_budget:.2f}). Skipping Blinkit/Zepto polling.")
        else:
            for (plat_key, pin_key), batch_items in apify_groups.items():
                try:
                    if plat_key == "Blinkit":
                        batch_map = await run_blocking(product_service.fetch_blinkit_batch_via_apify, batch_items, pin_key)
                    elif plat_key == "Swiggy":
                        batch_map = await run_blocking(product_service.fetch_swiggy_batch_via_apify, batch_items, pin_key)
                    else:
                        batch_map = await run_blocking(product_service.fetch_zepto_batch_via_apify, batch_items, pin_key)
                    for it in batch_items:
                        iid = it["item_id"]
                        if iid in batch_map:
                            fetch_cache[(plat_key, iid, pin_key)] = batch_map[iid]
                        elif not product_service._get_apify_token():
                            fetch_cache[(plat_key, iid, pin_key)] = await run_blocking(product_service.fetch_product, it["url"], pin_key)
                except Exception as e:
                    logger.error(f"Error in batched Apify check for {plat_key} (PIN {pin_key}): {e}")

    best_price_digest_buckets: Dict[tuple, List[Dict[str, Any]]] = {}

    for item in due_products:
        product_id = item["id"]
        target_price = item["target_price"]
        chat_id = item["chat_id"]
        user_id = item["user_id"]
        currency = item["currency"]
        platform_key = item.get("platform", "Unknown")
        item_key = item.get("item_id") or item["url"]
        item_pins = item.get("pincodes") or database.parse_pincodes(item.get("pincode")) or [database.get_user_pincode(user_id)]

        pin_results = {pin: fetch_cache.get((platform_key, item_key, pin)) for pin in item_pins}

        # ====================================================
        # Multi-Pincode Availability Check & Notification
        # ====================================================
        if len(item_pins) > 1:
            summary = summarize_multi_pincode(pin_results, currency)
            curr_pin_status = summary["pin_status"]
            prod_data = summary["best_data"]
            if not curr_pin_status or not prod_data:
                continue

            title = prod_data["title"]
            prod_url = prod_data["url"]
            image_url = prod_data.get("image_url")
            platform = prod_data["platform"]
            badge = prod_data.get("platform_badge", platform)
            title_escaped = html.escape(title[:75])
            badge_escaped = html.escape(badge)
            offers_block = format_offers_block(prod_data.get("offers"))
            curr_offers = prod_data.get("offers") or []
            clean_curr_offers = [str(o).strip() for o in curr_offers if str(o).strip()]
            prev_offers = item.get("offers") or []
            clean_prev_offers = [str(o).strip() for o in prev_offers if str(o).strip()]

            prev_pin_status = item.get("pincode_status") or {}
            any_in_stock = any(curr_pin_status.values())
            new_price = summary["best_price"]

            if curr_pin_status == prev_pin_status:
                _PENDING_MULTIPIN_STATE.pop(product_id, None)
            elif _confirm_multipin_transition(product_id, prev_pin_status, curr_pin_status):
                database.update_product_pincode_status(product_id, curr_pin_status)
                database.update_product_stock_status(
                    product_id,
                    is_in_stock=any_in_stock,
                    current_price=new_price if any_in_stock and new_price > 0 else None,
                )
                logger.info(f"Multi-PIN Availability Change: #{product_id} on {platform} -> {curr_pin_status}")

                multi_text = (
                    f"{summary['banner']}\n"
                    f"━━━━━━━━━━━━━━━━━━━\n"
                    f"🏷️ <b>{badge_escaped}</b>\n"
                    f"📦 <b>{title_escaped}...</b>\n\n"
                    f"{summary['summary_line']}\n\n"
                    f"📍 <b>PIN Code Breakdown:</b>\n"
                    f"{summary['lines_text']}\n"
                    f"{offers_block}"
                    f"━━━━━━━━━━━━━━━━━━━"
                )
                multi_kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton(f"🛒 {'Buy Now on' if any_in_stock else 'View on'} {platform}", url=prod_url)],
                    [
                        InlineKeyboardButton("📍 Edit PINs", callback_data=f"prodpin_{product_id}_menu"),
                        InlineKeyboardButton("🛑 Stop Tracking", callback_data=f"del_{product_id}"),
                    ],
                ])
                sent = await send_alert_safely(
                    context, chat_id, user_id, multi_text, image_url, multi_kb,
                    alert_type="multi_pin", product_id=product_id, platform=platform, title=title,
                )
                if not sent:
                    continue
                await asyncio.sleep(0.5)

            if not any_in_stock or new_price <= 0:
                database.touch_product_last_checked(product_id)
                continue

            database.update_product_price(product_id, new_price)
            database.record_price_history(product_id, new_price, is_in_stock=True)
            if prod_data.get("sellers"):
                database.update_product_sellers(product_id, prod_data["sellers"])
            if clean_curr_offers:
                database.update_product_offers(product_id, merge_offers_history(clean_prev_offers, clean_curr_offers))
            bp = compute_best_price_breakdown(new_price, clean_curr_offers)
            prev_best = item.get("best_effective_price")
            database.update_product_best_effective_price(product_id, bp["best_price"])
            pins_display = ", ".join(summary["in_stock_pins"])

            if not is_restock_only(target_price) and new_price <= target_price:
                database.mark_product_triggered(product_id, new_price)
                if clean_curr_offers:
                    database.update_product_offers(product_id, clean_curr_offers)
                savings = item["initial_price"] - new_price
                savings_pct = (savings / item["initial_price"] * 100) if item["initial_price"] > 0 else 0
                update_text = (
                    f"🎉🚨 <b>{badge_escaped} PRICE DROP TARGET REACHED!</b> 🚨🎉\n"
                    f"━━━━━━━━━━━━━━━━━━━\n"
                    f"📦 <b>{title_escaped}...</b>\n\n"
                    f"🔥 <b>Current Price:</b> <code>{currency}{new_price:,.2f}</code>\n"
                    f"🎯 <b>Your Target:</b> <code>{currency}{target_price:,.2f}</code>\n"
                    f"💰 <b>You Save:</b> <code>{currency}{savings:,.2f} ({savings_pct:.1f}% OFF)</code>\n"
                    f"📍 <b>In Stock at PIN(s):</b> <code>{pins_display}</code>\n"
                    f"{offers_block}"
                    f"━━━━━━━━━━━━━━━━━━━\n"
                    f"⚡ Target price reached! Click below to buy or stop tracking."
                )
                reply_markup = InlineKeyboardMarkup([
                    [InlineKeyboardButton(f"🛒 Buy Now on {platform}", url=prod_url)],
                    [InlineKeyboardButton("🛑 Stop Tracking", callback_data=f"del_{product_id}")],
                ])
                await send_alert_safely(
                    context, chat_id, user_id, update_text, image_url, reply_markup,
                    alert_type="price_drop", product_id=product_id, platform=platform, title=title,
                )
                await asyncio.sleep(0.5)
            else:
                prev_known = float(item.get("current_price") or item.get("initial_price") or 0.0)
                send_rd, rd_amt, rd_pct = _should_send_rate_drop_alert(product_id, prev_known, new_price, target_price)
                if send_rd:
                    rd_text, rd_kb = _build_rate_drop_message(
                        badge_escaped, title_escaped, currency, prev_known, new_price, target_price,
                        pins_display, offers_block, platform, prod_url, product_id, rd_amt, rd_pct,
                    )
                    await send_alert_safely(
                        context, chat_id, user_id, rd_text, image_url, rd_kb,
                        alert_type="rate_drop", product_id=product_id, platform=platform, title=title,
                    )
                    await asyncio.sleep(0.5)
                elif (
                    prev_best is not None
                    and float(prev_best) > 0
                    and abs(bp["best_price"] - float(prev_best)) >= BEST_PRICE_CHANGE_MIN_INR
                ):
                    in_cnt = len(summary["in_stock_pins"])
                    tot_cnt = len(item_pins)
                    pin_line = f"In stock at {in_cnt}/{tot_cnt} pincodes ({pins_display})"
                    best_price_digest_buckets.setdefault((chat_id, user_id, platform), []).append({
                        "product_id": product_id,
                        "title": title,
                        "url": prod_url,
                        "base_price": bp["base_price"],
                        "best_price": bp["best_price"],
                        "prev_best": prev_best,
                        "tiers": bp["tiers"],
                        "seller": prod_data.get("seller") or "",
                        "pin_summary": pin_line,
                    })
            continue

        # ====================================================
        # Single-Pincode Check (Classic 4-Trigger Flow)
        # ====================================================
        pin = item_pins[0]
        prod_data = pin_results.get(pin)
        if not prod_data:
            continue

        curr_stock = prod_data.get("in_stock", True)
        new_price = prod_data.get("price") or 0.0
        curr_offers = prod_data.get("offers") or []
        clean_curr_offers = [str(o).strip() for o in curr_offers if str(o).strip()]

        title = prod_data["title"]
        prod_url = prod_data["url"]
        image_url = prod_data.get("image_url")
        platform = prod_data["platform"]
        badge = prod_data.get("platform_badge", platform)
        prev_stock = item.get("is_in_stock", 1)
        prev_offers = item.get("offers") or []
        clean_prev_offers = [str(o).strip() for o in prev_offers if str(o).strip()]

        title_escaped = html.escape(title[:75])
        badge_escaped = html.escape(badge)
        offers_block = format_offers_block(prod_data.get("offers"))

        if curr_stock is True:
            _PENDING_OOS_STRIKES.pop(product_id, None)

        if prev_stock == 1 and curr_stock is False:
            strikes = _PENDING_OOS_STRIKES.get(product_id, 0) + 1
            if strikes < OOS_CONFIRM_CHECKS:
                _PENDING_OOS_STRIKES[product_id] = strikes
                logger.info(f"Pending OOS confirmation ({strikes}/{OOS_CONFIRM_CHECKS}) for #{product_id} on {platform}")
                continue
            _PENDING_OOS_STRIKES.pop(product_id, None)

            database.update_product_stock_status(product_id, is_in_stock=False)
            database.update_product_pincode_status(product_id, {pin: False})
            if clean_curr_offers:
                database.update_product_offers(product_id, clean_curr_offers)
            logger.info(f"Stock Alert: #{product_id} on {platform} went OUT OF STOCK")

            oos_text = (
                f"⚠️🚨 <b>{badge_escaped} OUT OF STOCK ALERT!</b> 🚨⚠️\n"
                f"━━━━━━━━━━━━━━━━━━━\n"
                f"📦 <b>{title_escaped}...</b>\n\n"
                f"❌ This product has just gone <b>Out of Stock</b>!\n"
                f"📍 <b>Delivery PIN:</b> <code>{pin}</code>\n"
                f"━━━━━━━━━━━━━━━━━━━\n"
                f"🔔 <i>We are actively monitoring restocks and will immediately notify you the moment it is Back in Stock!</i>"
            )
            keyboard = [
                [InlineKeyboardButton(f"🛒 View on {platform}", url=prod_url)],
                [InlineKeyboardButton("🛑 Stop Tracking", callback_data=f"del_{product_id}")]
            ]
            reply_markup = InlineKeyboardMarkup(keyboard)
            await send_alert_safely(
                context, chat_id, user_id, oos_text, image_url, reply_markup,
                alert_type="out_of_stock", product_id=product_id, platform=platform, title=title,
            )
            await asyncio.sleep(0.5)
            continue

        elif prev_stock == 0 and curr_stock is True:
            database.update_product_stock_status(product_id, is_in_stock=True, current_price=new_price)
            database.record_price_history(product_id, new_price, is_in_stock=True)
            database.update_product_pincode_status(product_id, {pin: True})
            if clean_curr_offers:
                database.update_product_offers(product_id, clean_curr_offers)
            if prod_data.get("sellers"):
                database.update_product_sellers(product_id, prod_data["sellers"])
            logger.info(f"Restock Alert: #{product_id} on {platform} is BACK IN STOCK (Price: {new_price})")

            restock_only = is_restock_only(target_price)
            target_line = (
                "🎯 <b>Alert Type:</b> <code>Back-in-Stock Restock Alert</code>"
                if restock_only
                else f"🎯 <b>Your Target Price:</b> <code>{currency}{target_price:,.2f}</code>"
            )
            restock_text = (
                f"🟢🎉 <b>{badge_escaped} BACK IN STOCK ALERT!</b> 🎉🟢\n"
                f"━━━━━━━━━━━━━━━━━━━\n"
                f"📦 <b>{title_escaped}...</b>\n\n"
                f"✅ <b>Hooray! This item is now available to order!</b>\n"
                f"💰 <b>Live Price:</b> <code>{currency}{new_price:,.2f}</code>\n"
                f"{target_line}\n"
                f"📍 <b>Delivery PIN:</b> <code>{pin}</code>\n"
                f"{offers_block}"
                f"━━━━━━━━━━━━━━━━━━━\n"
                f"⚡ Hurry! Grab it before it sells out again."
            )
            keyboard = [
                [InlineKeyboardButton(f"🛒 Buy Now on {platform}", url=prod_url)],
                [InlineKeyboardButton("🛑 Stop Tracking", callback_data=f"del_{product_id}")]
            ]
            reply_markup = InlineKeyboardMarkup(keyboard)
            sent = await send_alert_safely(
                context, chat_id, user_id, restock_text, image_url, reply_markup,
                alert_type="restock", product_id=product_id, platform=platform, title=title,
            )
            if sent and (restock_only or (new_price > 0 and new_price <= target_price)):
                database.mark_product_triggered(product_id, new_price)
            await asyncio.sleep(0.5)
            continue

        elif curr_stock is False:
            database.touch_product_last_checked(product_id)
            continue

        if new_price <= 0:
            database.touch_product_last_checked(product_id)
            continue

        database.update_product_price(product_id, new_price)
        database.record_price_history(product_id, new_price, is_in_stock=True)
        if prod_data.get("sellers"):
            database.update_product_sellers(product_id, prod_data["sellers"])
        if clean_curr_offers:
            database.update_product_offers(product_id, merge_offers_history(clean_prev_offers, clean_curr_offers))
        bp = compute_best_price_breakdown(new_price, clean_curr_offers)
        prev_best = item.get("best_effective_price")
        database.update_product_best_effective_price(product_id, bp["best_price"])

        keyboard = [
            [InlineKeyboardButton(f"🛒 {'Buy Now on' if (not is_restock_only(target_price) and new_price <= target_price) else 'View on'} {platform}", url=prod_url)],
            [InlineKeyboardButton("🛑 Stop Tracking", callback_data=f"del_{product_id}")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)

        initial = item.get("initial_price", new_price)
        if initial > 1000 and new_price < initial * 0.15:
            accessory_words = ["case", "cover", "cable", "adapter", "protector", "strap", "guard", "skin"]
            if any(w in title.lower() for w in accessory_words) and not any(w in item.get("title", "").lower() for w in accessory_words):
                logger.warning(f"Accessory mismatch detected for item #{product_id} ({title}). Skipping drop alert.")
                continue

        if not is_restock_only(target_price) and new_price <= target_price:
            database.mark_product_triggered(product_id, new_price)
            if clean_curr_offers:
                database.update_product_offers(product_id, clean_curr_offers)
            logger.info(f"Price Drop Triggered: #{product_id} on {platform} at {new_price} (Target: {target_price})")

            savings = item["initial_price"] - new_price
            savings_pct = (savings / item["initial_price"] * 100) if item["initial_price"] > 0 else 0

            update_text = (
                f"🎉🚨 <b>{badge_escaped} PRICE DROP TARGET REACHED!</b> 🚨🎉\n"
                f"━━━━━━━━━━━━━━━━━━━\n"
                f"📦 <b>{title_escaped}...</b>\n\n"
                f"🔥 <b>Current Price:</b> <code>{currency}{new_price:,.2f}</code>\n"
                f"🎯 <b>Your Target:</b> <code>{currency}{target_price:,.2f}</code>\n"
                f"💰 <b>You Save:</b> <code>{currency}{savings:,.2f} ({savings_pct:.1f}% OFF)</code>\n"
                f"📍 <b>Delivery PIN:</b> <code>{pin}</code>\n"
                f"{offers_block}"
                f"━━━━━━━━━━━━━━━━━━━\n"
                f"⚡ Target price reached! Click below to buy or stop tracking."
            )
            await send_alert_safely(
                context, chat_id, user_id, update_text, image_url, reply_markup,
                alert_type="price_drop", product_id=product_id, platform=platform, title=title,
            )
            await asyncio.sleep(0.5)

        else:
            prev_known = float(item.get("current_price") or item.get("initial_price") or 0.0)
            send_rd, rd_amt, rd_pct = _should_send_rate_drop_alert(product_id, prev_known, new_price, target_price)
            if send_rd:
                rd_text, rd_kb = _build_rate_drop_message(
                    badge_escaped, title_escaped, currency, prev_known, new_price, target_price,
                    pin, offers_block, platform, prod_url, product_id, rd_amt, rd_pct,
                )
                logger.info(f"Rate Drop Alert Triggered: #{product_id} on {platform} ({prev_known} -> {new_price})")
                await send_alert_safely(
                    context, chat_id, user_id, rd_text, image_url, rd_kb,
                    alert_type="rate_drop", product_id=product_id, platform=platform, title=title,
                )
                await asyncio.sleep(0.5)
            elif (
                prev_best is not None
                and float(prev_best) > 0
                and abs(bp["best_price"] - float(prev_best)) >= BEST_PRICE_CHANGE_MIN_INR
            ):
                best_price_digest_buckets.setdefault((chat_id, user_id, platform), []).append({
                    "product_id": product_id,
                    "title": title,
                    "url": prod_url,
                    "base_price": bp["base_price"],
                    "best_price": bp["best_price"],
                    "prev_best": prev_best,
                    "tiers": bp["tiers"],
                    "seller": prod_data.get("seller") or "",
                    "pin_summary": f"Deliverable to PIN {pin}",
                })
            else:
                logger.debug(f"Silent check #{product_id} on {platform}: {new_price} > target {target_price}")

    # Flush batched "🏦 Best price changed" digests per (chat, user, platform)
    for (d_chat_id, d_user_id, d_platform), entries in best_price_digest_buckets.items():
        digest_msgs = format_best_price_digest_messages(d_platform, entries, chunk_size=5)
        for msg_html in digest_msgs:
            await send_alert_safely(
                context,
                d_chat_id,
                d_user_id,
                msg_html,
                None,
                None,
                alert_type="best_price_changed",
                product_id=entries[0]["product_id"],
                platform=d_platform,
                title=f"Best price changed ({len(entries)} items)",
                disable_web_page_preview=True,
            )
            await asyncio.sleep(0.4)


# ---------------------------------------------------------
# Main Application Launcher
# ---------------------------------------------------------

def main() -> None:
    """Initialize and run the Price Drop Tracker Bot."""
    if not BOT_TOKEN:
        print("❌ Error: TELEGRAM_BOT_TOKEN is not set in .env file!")
        return

    database.init_db()
    logger.info("Price Tracker Database initialized successfully with WAL mode.")

    # Start embedded Admin Web Dashboard on $PORT (shares SQLite WAL DB on Railway)
    try:
        import admin_web
        admin_web.start_admin_server()
    except Exception as web_err:
        logger.warning(f"Admin Webapp skipped: {web_err}")

    app = ApplicationBuilder().token(BOT_TOKEN).build()

    # Commands
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("track", track_command))
    app.add_handler(CommandHandler("alert", track_command))
    app.add_handler(CommandHandler("pincode", pincode_command))
    app.add_handler(CommandHandler("setpin", pincode_command))
    app.add_handler(CommandHandler("pin", pincode_command))
    app.add_handler(CommandHandler("products", list_products_command))
    app.add_handler(CommandHandler("alerts", list_products_command))
    app.add_handler(CommandHandler("tracked", list_products_command))
    app.add_handler(CommandHandler("offers", offers_command))
    app.add_handler(CommandHandler("offer", offers_command))
    app.add_handler(CommandHandler("sellers", sellers_command))
    app.add_handler(CommandHandler("seller", sellers_command))
    app.add_handler(CommandHandler("deltrack", deltrack_command))
    app.add_handler(CommandHandler("cleartrack", cleartrack_command))

    # Interactive button handler
    app.add_handler(CallbackQueryHandler(callback_handler))

    # Direct message handler (Auto-detects when a product link is pasted)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_url_message))

    # Background Job: Configurable polling interval (default: 900s / 15 minutes)
    try:
        poll_interval = max(60, int(database.get_setting("check_interval", str(CHECK_INTERVAL)) or CHECK_INTERVAL))
    except (TypeError, ValueError):
        poll_interval = CHECK_INTERVAL
    if app.job_queue:
        app.job_queue.run_repeating(
            check_prices_job,
            interval=poll_interval,
            first=15,
            data=poll_interval,
            job_kwargs={"max_instances": 1, "coalesce": True},
        )
        logger.info(f"Price drop background job registered ({poll_interval}s interval - every {format_interval(poll_interval)}).")

    print("\n" + "=" * 65)
    print("🛍️ Multi-Platform Price Drop Bot (@Stockmightybot) Live!")
    print("=" * 65)
    print("Monitoring 14 Platforms: Amazon, Flipkart, Myntra, Nykaa, Tira, Meesho, Savana, JioMart, Reliance Digital, Croma, Samsung, Swiggy, Blinkit & Zepto...\n")

    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
