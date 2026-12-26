"""Product Scraping & Price Extraction Service for Indian & Global E-Commerce.

Supports 14 major platforms:
1. Amazon (amazon.in, amazon.com, amzn.to, amzn.in)
2. Flipkart (flipkart.com, dl.flipkart.com)
3. Myntra (myntra.com)
4. Nykaa (nykaa.com)
5. Tira Beauty (tirabeauty.com)
6. Meesho (meesho.com)
7. Savana (savana.com, sharein.savana.com)
8. JioMart (jiomart.com)
9. Reliance Digital (reliancedigital.in)
10. Croma (croma.com)
11. Samsung India (samsung.com/in)
12. Swiggy Instamart (swiggy.com)
13. Blinkit (blinkit.com)
14. Zepto (zeptonow.com, zepto.com)

Uses curl_cffi for realistic browser TLS fingerprinting, location cookies,
and robust selector cascading to reliably extract live prices, titles, images, and item IDs.
"""

from __future__ import annotations

import os
import html as _html
import json
import re
import time
import logging
import threading
import urllib.parse
import urllib.request
from datetime import datetime, timezone, date, timedelta
from typing import Optional, Dict, Any, List
from curl_cffi import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

# Camoufox stealth browser integration (C++ engine level anti-bot bypass)
# Verify both package AND local browser binary are installed (instant disk check, no network)
try:
    from camoufox.sync_api import Camoufox
    from camoufox.pkgman import installed_verstr as _camoufox_installed_verstr
    _camoufox_installed_verstr()
    CAMOUFOX_AVAILABLE = True
except Exception:
    CAMOUFOX_AVAILABLE = False

# Global lock to ensure only 1 Camoufox headless browser instance runs at a time (prevents OOM on 512MB RAM)
_CAMOUFOX_LOCK = threading.Lock()

# ---------------------------------------------------------------------
# Webshare / Dual-Account 15-Day Proxy Rotation Manager
# ---------------------------------------------------------------------
_PROXY_LOCK = threading.Lock()
_PROXY_CACHE: List[str] = []
_PROXY_CACHE_TS: float = 0.0
_PROXY_CACHE_TTL: float = 3600.0  # Refresh Webshare list every 1 hour
_PROXY_CACHE_SLOT: str = ""
_ACTIVE_WEBSHARE_SLOT: str = ""
_PROXY_EXHAUSTED_BY_SLOT: Dict[str, float] = {}
_PROXY_EXHAUSTED_UNTIL: float = 0.0
_PROXMINT_CACHE: List[str] = []
_PROXMINT_CACHE_TS: float = 0.0
_PROXMINT_CACHE_TTL: float = 900.0  # Refresh ProxMint Indian free proxies every 15 minutes


def _clean_env_val(raw: Optional[str]) -> str:
    return (raw or "").strip().strip('"').strip("'")


def _get_webshare_accounts() -> List[Dict[str, str]]:
    """Return configured Webshare accounts in canonical slot descriptors ('new', 'old')."""
    accounts: List[Dict[str, str]] = []
    new_key = _clean_env_val(os.getenv("webshare_io_new") or os.getenv("WEBSHARE_IO_NEW"))
    old_key = _clean_env_val(os.getenv("webshare_io") or os.getenv("WEBSHARE_IO") or os.getenv("WEBSHARE_API_KEY"))
    if new_key:
        accounts.append({"slot": "new", "label": "webshare_io_new", "key": new_key})
    if old_key and old_key != new_key:
        accounts.append({"slot": "old", "label": "webshare_io", "key": old_key})
    return accounts


def _get_webshare_rotation_state(today: Optional[date] = None) -> Dict[str, Any]:
    """Compute 15-day alternating schedule between 'new' (webshare_io_new) and 'old' (webshare_io)."""
    start_str = _clean_env_val(os.getenv("WEBSHARE_ROTATION_START")) or "2026-12-26"
    try:
        start_date = date.fromisoformat(start_str)
    except Exception:
        start_date = date(2026, 12, 26)
    try:
        rotation_days = max(1, int(_clean_env_val(os.getenv("WEBSHARE_ROTATION_DAYS")) or "15"))
    except Exception:
        rotation_days = 15

    cur_day = today or datetime.now(timezone.utc).date()
    days_elapsed = max(0, (cur_day - start_date).days)
    cycle_index = days_elapsed // rotation_days
    scheduled_slot = "new" if (cycle_index % 2 == 0) else "old"
    other_slot = "old" if scheduled_slot == "new" else "new"
    next_switch = start_date + timedelta(days=(cycle_index + 1) * rotation_days)
    days_until_switch = max(0, (next_switch - cur_day).days)
    return {
        "scheduled_slot": scheduled_slot,
        "order": [scheduled_slot, other_slot],
        "rotation_days": rotation_days,
        "start_date": start_date.isoformat(),
        "next_switch_date": next_switch.isoformat(),
        "days_until_switch": days_until_switch,
    }


def _recompute_all_exhausted_until(now: Optional[float] = None) -> None:
    """Update global _PROXY_EXHAUSTED_UNTIL: >now only when every configured Webshare slot is in cooldown."""
    global _PROXY_EXHAUSTED_UNTIL
    t = time.time() if now is None else now
    accounts = _get_webshare_accounts()
    if not accounts:
        _PROXY_EXHAUSTED_UNTIL = 0.0
        return
    expiries = [_PROXY_EXHAUSTED_BY_SLOT.get(acc["slot"], 0.0) for acc in accounts]
    if all(exp > t for exp in expiries):
        _PROXY_EXHAUSTED_UNTIL = min(expiries)
    else:
        _PROXY_EXHAUSTED_UNTIL = 0.0


def _fetch_proxmint_in_proxies(min_score: int = 70, min_uptime: int = 80, limit: int = 8) -> List[str]:
    """Fetch high-score Indian HTTP proxies from ProxMint as a free fallback (cached 15 min)."""
    global _PROXMINT_CACHE, _PROXMINT_CACHE_TS
    if os.getenv("ENABLE_PROXMINT_FALLBACK", "1").strip() in ("0", "false", "False", "no"):
        return []
    now = time.time()
    if _PROXMINT_CACHE and (now - _PROXMINT_CACHE_TS) < _PROXMINT_CACHE_TTL:
        return list(_PROXMINT_CACHE)

    out: List[str] = []
    try:
        r = requests.get(
            "https://proxmint.com/api/free-proxies?country=in&protocol=http&format=json",
            timeout=10,
        )
        if r.status_code == 200:
            rows = (r.json() or {}).get("rows") or []
            filtered = [
                row for row in rows
                if isinstance(row, dict)
                and row.get("ip")
                and row.get("port")
                and int(row.get("score") or 0) >= min_score
                and int(row.get("uptimePct") or 0) >= min_uptime
            ]
            filtered.sort(
                key=lambda row: (
                    1 if str(row.get("anonymity") or "").lower() == "elite" else 0,
                    int(row.get("score") or 0),
                    int(row.get("uptimePct") or 0),
                ),
                reverse=True,
            )
            out = [f"http://{row['ip']}:{row['port']}" for row in filtered[:limit]]
            if out:
                logger.info(f"Loaded {len(out)} ProxMint Indian fallback proxy endpoint(s) (score>={min_score}).")
    except Exception as exc:
        logger.debug(f"ProxMint fallback fetch failed: {exc}")

    _PROXMINT_CACHE = out
    _PROXMINT_CACHE_TS = now
    return list(out)


def mark_proxies_exhausted(cooldown_sec: int = 3600, slot: Optional[str] = None) -> None:
    """Temporarily disable active Webshare slot after HTTP 402 / bandwidth exhaustion and fail over."""
    global _PROXY_CACHE, _PROXY_CACHE_SLOT, _ACTIVE_WEBSHARE_SLOT
    now = time.time()
    with _PROXY_LOCK:
        target_slot = slot or _ACTIVE_WEBSHARE_SLOT
        if target_slot:
            prev_exp = _PROXY_EXHAUSTED_BY_SLOT.get(target_slot, 0.0)
            _PROXY_EXHAUSTED_BY_SLOT[target_slot] = now + max(60, int(cooldown_sec))
            if now >= prev_exp:
                logger.warning(f"Webshare slot '{target_slot}' bandwidth exhausted (HTTP 402 / 0 GB remaining). Failing over.")
        _PROXY_CACHE = []
        _PROXY_CACHE_SLOT = ""
        if target_slot == _ACTIVE_WEBSHARE_SLOT:
            _ACTIVE_WEBSHARE_SLOT = ""
        _recompute_all_exhausted_until(now)


def _get_proxy_pool(force_refresh: bool = False) -> List[str]:
    """Return proxy URLs using 15-day dual-account Webshare rotation with quota failover & ProxMint fallback."""
    global _PROXY_CACHE, _PROXY_CACHE_TS, _PROXY_CACHE_SLOT, _ACTIVE_WEBSHARE_SLOT, _PROXY_EXHAUSTED_UNTIL
    now = time.time()
    with _PROXY_LOCK:
        direct_proxy = _clean_env_val(os.getenv("PROXY_URL"))
        if direct_proxy:
            _PROXY_CACHE = [direct_proxy]
            _PROXY_CACHE_TS = now
            _PROXY_CACHE_SLOT = "direct_env"
            _ACTIVE_WEBSHARE_SLOT = "direct_env"
            _PROXY_EXHAUSTED_UNTIL = 0.0
            return list(_PROXY_CACHE)

        accounts = _get_webshare_accounts()
        if not accounts:
            _PROXY_CACHE = []
            _PROXY_CACHE_TS = now
            _PROXY_CACHE_SLOT = ""
            _ACTIVE_WEBSHARE_SLOT = ""
            return _fetch_proxmint_in_proxies()

        rot = _get_webshare_rotation_state()
        by_slot = {acc["slot"]: acc for acc in accounts}
        ordered_accounts = [by_slot[s] for s in rot["order"] if s in by_slot]

        preferred_slot = ""
        for acc in ordered_accounts:
            if now >= _PROXY_EXHAUSTED_BY_SLOT.get(acc["slot"], 0.0):
                preferred_slot = acc["slot"]
                break

        if not preferred_slot:
            _recompute_all_exhausted_until(now)
            return _fetch_proxmint_in_proxies()

        if (
            not force_refresh
            and _PROXY_CACHE
            and (now - _PROXY_CACHE_TS) < _PROXY_CACHE_TTL
            and _PROXY_CACHE_SLOT == preferred_slot
        ):
            return list(_PROXY_CACHE)

        for acc in ordered_accounts:
            slot = acc["slot"]
            label = acc["label"]
            token_or_url = acc["key"]
            if now < _PROXY_EXHAUSTED_BY_SLOT.get(slot, 0.0):
                continue

            if token_or_url.startswith(("http://", "https://", "socks4://", "socks5://")):
                _PROXY_CACHE = [token_or_url]
                _PROXY_CACHE_TS = now
                _PROXY_CACHE_SLOT = slot
                _ACTIVE_WEBSHARE_SLOT = slot
                _recompute_all_exhausted_until(now)
                return list(_PROXY_CACHE)

            # Skip Webshare account when free/plan bandwidth quota is exhausted
            try:
                ws_stats = _fetch_single_webshare_stats(slot, token_or_url, label, force_refresh=force_refresh)
                if ws_stats.get("ok") and float(ws_stats.get("bandwidth_remaining_gb") or 0.0) <= 0.001:
                    logger.warning(f"Webshare ({label}) quota exhausted (0.0 GB remaining). Trying next account/fallback.")
                    _PROXY_EXHAUSTED_BY_SLOT[slot] = now + 3600.0
                    continue
            except Exception:
                pass

            # Treat as Webshare API v2 Token
            pool: List[str] = []
            hdrs = {"Authorization": f"Token {token_or_url}"}
            try:
                r_cfg = requests.get("https://proxy.webshare.io/api/v2/proxy/config/", headers=hdrs, timeout=10)
                if r_cfg.status_code == 200:
                    cfg = r_cfg.json()
                    uname = cfg.get("username")
                    pwd = cfg.get("password")
                    if uname and pwd:
                        pool.append(f"http://{uname}-rotate:{pwd}@p.webshare.io:80")
            except Exception as e:
                logger.debug(f"Webshare ({label}) config fetch failed: {e}")

            try:
                r_list = requests.get(
                    "https://proxy.webshare.io/api/v2/proxy/list/?mode=direct&page=1&page_size=25",
                    headers=hdrs,
                    timeout=10,
                )
                if r_list.status_code == 200:
                    for item in r_list.json().get("results", []):
                        if not item.get("valid", True):
                            continue
                        u = item.get("username")
                        p = item.get("password")
                        addr = item.get("proxy_address")
                        port = item.get("port")
                        if u and p and addr and port:
                            px_url = f"http://{u}:{p}@{addr}:{port}"
                            if px_url not in pool:
                                pool.append(px_url)
            except Exception as e:
                logger.debug(f"Webshare ({label}) proxy list fetch failed: {e}")

            if pool:
                logger.info(
                    f"Loaded {len(pool)} Webshare proxy endpoint(s) from [{label}] "
                    f"(next 15-day switch: {rot['next_switch_date']})."
                )
                _PROXY_CACHE = pool
                _PROXY_CACHE_TS = now
                _PROXY_CACHE_SLOT = slot
                _ACTIVE_WEBSHARE_SLOT = slot
                _recompute_all_exhausted_until(now)
                return list(_PROXY_CACHE)

        _PROXY_CACHE = []
        _PROXY_CACHE_TS = now
        _PROXY_CACHE_SLOT = ""
        _ACTIVE_WEBSHARE_SLOT = ""
        _recompute_all_exhausted_until(now)
        if _PROXY_EXHAUSTED_UNTIL <= now:
            _PROXY_EXHAUSTED_UNTIL = now + 300.0
        return _fetch_proxmint_in_proxies()


def get_proxy_dict(index: int = 0) -> Optional[Dict[str, str]]:
    """Return curl_cffi proxies dict for the specified pool index, or None if no proxy configured."""
    pool = _get_proxy_pool()
    if not pool:
        return None
    px = pool[index % len(pool)]
    return {"http": px, "https": px}


def get_camoufox_proxy(index: int = 0) -> Optional[Dict[str, str]]:
    """Return Playwright/Camoufox proxy config dict from paid/dedicated pool (skip free public proxies)."""
    if time.time() < _PROXY_EXHAUSTED_UNTIL:
        return None
    pool = _get_proxy_pool()
    if not pool:
        return None
    raw = pool[index % len(pool)]
    if "@" not in raw and not os.getenv("PROXY_URL"):
        return None
    parsed = urllib.parse.urlparse(raw)
    if not parsed.hostname or not parsed.port:
        return None
    cfg: Dict[str, str] = {"server": f"{parsed.scheme or 'http'}://{parsed.hostname}:{parsed.port}"}
    if parsed.username:
        cfg["username"] = urllib.parse.unquote(parsed.username)
    if parsed.password:
        cfg["password"] = urllib.parse.unquote(parsed.password)
    return cfg


def fetch_page_with_camoufox(url: str, timeout_ms: int = 25000, pincode: Optional[str] = None) -> Optional[str]:
    """Render full dynamic JavaScript page using Camoufox stealth browser with single-instance memory protection."""
    if not CAMOUFOX_AVAILABLE:
        return None

    # Acquire lock without blocking indefinitely to prevent process hangs
    if not _CAMOUFOX_LOCK.acquire(timeout=30.0):
        logger.warning(f"Camoufox lock busy, skipping browser fetch for {url[:50]}")
        return None

    try:
        logger.info(f"🦊 Invoking Camoufox stealth browser for {url[:60]}...")

        def _try_camoufox(proxy_cfg: Optional[Dict[str, str]]) -> Optional[str]:
            cam_kwargs: Dict[str, Any] = {"headless": True, "humanize": True}
            if proxy_cfg:
                cam_kwargs["proxy"] = proxy_cfg
            with Camoufox(**cam_kwargs) as browser:
                page = browser.new_page()
                if pincode:
                    pin = str(pincode).strip()
                    try:
                        page.set_extra_http_headers({
                            "Cookie": f"pincode={pin}; delivery_pincode={pin}; pin={pin}; _pincode={pin}"
                        })
                    except Exception:
                        pass
                page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                page.wait_for_timeout(2000)
                rendered = page.content()
                if rendered and len(rendered) > 500:
                    return rendered
            return None

        cam_proxy = get_camoufox_proxy(0)
        try:
            res_html = _try_camoufox(cam_proxy)
            if res_html:
                return res_html
        except Exception as e:
            err_s = str(e)
            if "402" in err_s or "Payment Required" in err_s:
                mark_proxies_exhausted()
            logger.debug(f"Camoufox stealth fetch failed (proxy={bool(cam_proxy)}) for {url[:60]}: {e}")
            if cam_proxy:
                try:
                    res_direct = _try_camoufox(None)
                    if res_direct:
                        return res_direct
                except Exception as e2:
                    logger.debug(f"Camoufox direct retry failed for {url[:60]}: {e2}")
    finally:
        _CAMOUFOX_LOCK.release()
    return None

# Default realistic browser headers with metro pincode cookies for Indian e-commerce
HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-IN,en-US;q=0.9,en;q=0.8,hi;q=0.7",
    "Cache-Control": "max-age=0",
    "Sec-Ch-Ua": '"Not A(Brand";v="99", "Google Chrome";v="121", "Chromium";v="121"',
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"Windows"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
    "Cookie": "pincode=110001; delivery_pincode=110001; pin=110001; _pincode=110001; city=Delhi",
}


def get_headers_for_pincode(pincode: Optional[str] = "110001") -> Dict[str, str]:
    """Generate realistic browser headers configured with user delivery pincode."""
    pin = str(pincode).strip() if pincode else "110001"
    hdrs = dict(HEADERS)
    hdrs["Cookie"] = f"pincode={pin}; delivery_pincode={pin}; pin={pin}; _pincode={pin}; location_pincode={pin}; city_pincode={pin}"
    return hdrs

# Dedicated clean browser headers for Amazon (no Indian pincode cookies that trigger bot WAF)
AMAZON_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-IN,en-US;q=0.9,en;q=0.8,hi;q=0.7",
    "Accept-Encoding": "gzip, deflate, br",
    "DNT": "1",
    "Upgrade-Insecure-Requests": "1",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
}


def clean_url_from_text(raw_text: str) -> str:
    """Extract clean URL if user shared a message with words and a link."""
    m = re.search(r"https?://[^\s]+", raw_text)
    if m:
        return m.group(0).strip(").,>\"'")
    return raw_text.strip()


def detect_platform(url_or_text: str) -> str:
    """Detect platform from URL or ASIN across 14 supported Indian e-commerce & quick-commerce stores."""
    text = url_or_text.lower().strip()
    if "reliancedigital.in" in text:
        return "RelianceDigital"
    if "croma.com" in text:
        return "Croma"
    if "jiomart.com" in text:
        return "JioMart"
    if "samsung.com" in text:
        return "Samsung"
    if "flipkart.com" in text or "dl.flipkart.com" in text or any(d in text for d in ("fkrt.co", "fkrt.it", "fkrt.in", "fkrt.cc")):
        return "Flipkart"
    if "myntra.com" in text:
        return "Myntra"
    if "nykaa.com" in text or "nykaafashion.com" in text:
        return "Nykaa"
    if "tirabeauty.com" in text or "tira." in text:
        return "Tira"
    if "meesho.com" in text:
        return "Meesho"
    if "savana.com" in text or "sharein.savana.com" in text:
        return "Savana"
    if "swiggy.com" in text or "instamart.in" in text:
        return "Swiggy"
    if "blinkit.com" in text:
        return "Blinkit"
    if "zeptonow.com" in text or "zepto.com" in text:
        return "Zepto"
    if "amazon." in text or "amzn." in text or re.match(r"^[A-Z0-9]{10}$", url_or_text.strip()):
        return "Amazon"
    return "Unknown"


# =====================================================================
# Offer / Bank Discount / Coupon Extractors
# =====================================================================

def _dedupe_offers(offers: List[str], limit: int = 25) -> List[str]:
    """Normalize whitespace, deduplicate offers case-insensitively, and cap list size."""
    cleaned: List[str] = []
    seen = set()
    for raw in offers:
        text = " ".join(str(raw).split()).strip(" |•-")
        if len(text) < 6:
            continue
        key = text.lower()
        if key not in seen:
            seen.add(key)
            cleaned.append(text)
        if len(cleaned) >= limit:
            break
    return cleaned


def extract_amazon_offers(soup: BeautifulSoup) -> List[str]:
    """Extract Bank Offers, Cashback, No Cost EMI, Partner Offers, and Coupons from Amazon HTML."""
    offers: List[str] = []

    # 1. Clippable Amazon Coupons (e.g. "Apply ₹500 coupon")
    for sel in ["#couponBadgeRegularVpc", ".couponLabelText", "#promoPriceBlockMessage_feature_div label"]:
        cel = soup.select_one(sel)
        if cel:
            c_txt = " ".join(cel.get_text(" ", strip=True).split())
            c_txt = re.sub(r"\bTerms\b.*$", "", c_txt, flags=re.I).strip()
            if c_txt and len(c_txt) >= 5:
                if "coupon" not in c_txt.lower():
                    c_txt = f"Coupon: {c_txt}"
                offers.append(c_txt)
                break

    # 2. Structured Offer Cards ([id^='itembox-']) in priority order
    priority_ids = [
        "itembox-InstantBankDiscount",
        "itembox-GCCashback",
        "itembox-Cashback",
        "itembox-NoCostEmi",
        "itembox-Partner",
    ]
    all_boxes = soup.select("[id^='itembox-']")
    box_map = {el.get("id"): el for el in all_boxes if el.get("id")}
    ordered_ids = [i for i in priority_ids if i in box_map] + [i for i in box_map if i not in priority_ids]

    for bid in ordered_ids:
        el = box_map[bid]
        title_el = el.select_one(".offers-items-title")
        content_el = el.select_one(".offers-items-content")
        t_txt = " ".join(title_el.get_text(" ", strip=True).split()) if title_el else ""
        c_txt = " ".join(content_el.get_text(" ", strip=True).split()) if content_el else ""

        if not c_txt:
            c_txt = " ".join(el.get_text(" ", strip=True).split())
            if t_txt and c_txt.lower().startswith(t_txt.lower()):
                c_txt = c_txt[len(t_txt):].strip(" :-")

        # Strip trailing UI noise like "1 offer", "2 offers", "See more", "Details"
        c_txt = re.sub(r"\b\d+\s+offers?\b.*$", "", c_txt, flags=re.I).strip(" .:-")
        c_txt = re.sub(r"\b(?:See more|Details|T&C)\b.*$", "", c_txt, flags=re.I).strip(" .:-")

        if c_txt and len(c_txt) >= 8:
            if t_txt and not c_txt.lower().startswith(t_txt.lower()):
                offers.append(f"{t_txt}: {c_txt}")
            else:
                offers.append(c_txt)

    # 3. Alternate Amazon SOPP vertical offer list (.sopp-offer-container)
    sopp_items: List[tuple[int, str]] = []
    for el in soup.select(".sopp-offer-container"):
        title_el = el.select_one(".sopp-offer-title")
        desc_el = el.select_one(".description")
        if not title_el or not desc_el:
            continue
        t_txt = " ".join(title_el.get_text(" ", strip=True).split()).rstrip(":").strip()
        c_txt = " ".join(desc_el.get_text(" ", strip=True).split())
        c_txt = re.sub(r"\b(?:View products|See All|See more|Details|T&C)\b.*$", "", c_txt, flags=re.I).strip(" .:-")
        if not c_txt or len(c_txt) < 8:
            continue
        formatted = f"{t_txt}: {c_txt}" if t_txt and not c_txt.lower().startswith(t_txt.lower()) else c_txt
        tl = t_txt.lower()
        prio = 0 if "bank" in tl else (1 if "cashback" in tl else (2 if "partner" in tl else 3))
        sopp_items.append((prio, formatted))

    for _, formatted in sorted(sopp_items, key=lambda x: x[0]):
        offers.append(formatted)

    return _dedupe_offers(offers, limit=25)


def extract_flipkart_offers(soup: BeautifulSoup, raw_html: str) -> List[str]:
    """Extract Bank Offers, Credit Card Cashback, and Available Offers from Flipkart HTML/JSON."""
    offers: List[str] = []
    bank_summary_fallback: Optional[str] = None

    # 1. Modern Flipkart ATLAS_NEP_V2 embedded JSON ("type":"NepOffers")
    in_emi_section = False
    nep_matches = list(re.finditer(r'"type"\s*:\s*"NepOffers"', raw_html))
    for idx, m in enumerate(nep_matches):
        next_start = nep_matches[idx + 1].start() if idx + 1 < len(nep_matches) else m.start() + 900
        chunk = raw_html[m.start():min(next_start, m.start() + 900)]
        otype_m = re.search(r'"offerType"\s*:\s*"([^"]+)"', chunk)
        otype_val = otype_m.group(1).upper() if otype_m else ""
        if otype_val == "EXCHANGE":
            continue
        if otype_val == "PBO":
            in_emi_section = False
        elif otype_val == "PBO_EMI":
            in_emi_section = True

        title_m = re.search(r'"offerTitle"\s*:\s*"([^"]+)"', chunk)
        sub_m = re.search(r'"contentValue"\s*:\s*"([^"]+)"', chunk)
        disc_m = re.search(r'"discountedPriceText"\s*:\s*"([^"]+)"', chunk)

        otitle = title_m.group(1).strip() if title_m else ""
        osub = sub_m.group(1).strip() if sub_m else ""
        odisc = disc_m.group(1).strip() if disc_m else ""

        if otitle and odisc:
            # Ignore placeholder zero discounts
            if re.search(r"₹\s*0\b", odisc):
                continue
            if osub and osub.lower() not in otitle.lower():
                offers.append(f"{otitle} ({osub}): {odisc}")
            else:
                offers.append(f"{otitle}: {odisc}")
        elif otitle and osub and re.search(r"(?:₹\s*[\d,]+\s*off|\d+%\s*off|cashback|no\s*cost\s*emi)", osub, re.I):
            # EMI / card offers where the discount amount is embedded in contentValue instead of discountedPriceText
            if re.search(r"₹\s*0\b", osub):
                continue
            tag = "EMI • " if (in_emi_section and "emi" not in osub.lower()) else ""
            offers.append(f"{otitle} ({tag}{osub})")
        elif not bank_summary_fallback:
            meta_k = re.search(r'"metaInfoLabelKey"\s*:\s*"([^"]*Bank offer[^"]*)"', chunk, re.I)
            meta_v = re.search(r'"metaInfoLabelValue"\s*:\s*"([^"]+)"', chunk)
            if meta_k and meta_v and not re.search(r"₹\s*0\b", meta_v.group(1)):
                bank_summary_fallback = f"{meta_k.group(1).strip()}: {meta_v.group(1).strip()}"

    if not offers and bank_summary_fallback:
        offers.append(bank_summary_fallback)

    # 2. Classic Flipkart Desktop DOM ("Available offers" list)
    if not offers:
        avail_node = soup.find(string=re.compile(r"Available offers", re.I))
        if avail_node and avail_node.parent:
            container = avail_node.parent.parent or avail_node.parent
            for li in container.find_all("li")[:20]:
                txt = " ".join(li.get_text(" ", strip=True).split())
                txt = re.sub(r"\b(?:T&C|View Plans|Know More)\b.*$", "", txt, flags=re.I).strip(" .:-")
                if len(txt) >= 12:
                    offers.append(txt)

    return _dedupe_offers(offers, limit=25)


def extract_croma_offers(pdp_data: Dict[str, Any]) -> List[str]:
    """Extract active non-disclaimer store/exchange offers and discount badges from Croma pdpData."""
    offers: List[str] = []
    now = datetime.now(timezone.utc)

    for item in pdp_data.get("storeoffer", []) or []:
        if not isinstance(item, dict):
            continue
        # Skip expired offers
        to_date_str = item.get("toDate")
        if to_date_str:
            try:
                s = str(to_date_str).strip()
                if len(s) >= 5 and (s[-5] in ("+", "-")) and s[-3] != ":":
                    s = s[:-2] + ":" + s[-2:]
                dt = datetime.fromisoformat(s)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                if dt < now:
                    continue
            except Exception:
                pass

        label = " ".join(str(item.get("storeOfferLabel") or "").split()).strip()
        prod_label_raw = str(item.get("productLabel") or "")
        prod_label = " ".join(BeautifulSoup(prod_label_raw, "html.parser").get_text(" ", strip=True).split()) if prod_label_raw else ""

        combined_lower = f"{label} {prod_label}".lower()
        # Skip generic legal/bulk-order policy notes
        if label.lower().startswith("note") or any(w in combined_lower for w in ["re-selling", "bulk purchase", "reserve the right to cancel"]):
            continue

        if label and prod_label and prod_label.lower() not in label.lower() and len(prod_label) <= 120:
            offers.append(f"{label}: {prod_label}")
        elif label and len(label) >= 8:
            offers.append(label)

    discount_val = pdp_data.get("discount")
    if discount_val and str(discount_val).strip() not in ("0", "0%", "None", ""):
        d_str = str(discount_val).strip()
        if "off" not in d_str.lower():
            d_str = f"{d_str} OFF"
        offers.append(f"Store Discount: {d_str}")

    return _dedupe_offers(offers, limit=25)


# =====================================================================
# Seller Extractors (Primary Buy Box + On-Demand Multi-Seller)
# =====================================================================

def extract_amazon_seller(soup: BeautifulSoup) -> Optional[str]:
    """Extract primary Buy Box seller name from Amazon product HTML."""
    for sel in [
        "#sellerProfileTriggerId",
        "#tabular-buybox-truncate-1 .tabular-buybox-text",
        "#tabular-buybox .tabular-buybox-text[tabular-attribute-name='Sold by']",
    ]:
        el = soup.select_one(sel)
        if el:
            txt = " ".join(el.get_text(" ", strip=True).split()).strip()
            if txt and len(txt) >= 2:
                return txt

    merch = soup.select_one("#merchant-info")
    if merch:
        m_txt = " ".join(merch.get_text(" ", strip=True).split())
        m = re.search(r"Sold by\s+(.+?)(?:\s+and\s+Fulfilled by|\s*\(|$)", m_txt, re.I)
        if m:
            return m.group(1).strip(" .")
    return None


def extract_flipkart_seller(soup: BeautifulSoup, raw_html: str) -> tuple[Optional[str], Optional[str]]:
    """Extract primary Buy Box seller name and 'See other sellers' URL from Flipkart HTML."""
    seller_name: Optional[str] = None
    other_sellers_url: Optional[str] = None

    # 1. Primary seller from DOM ("Seller: <NAME>") or embedded JSON
    seller_node = soup.find(string=re.compile(r"^\s*Seller:\s*\S+", re.I))
    if seller_node:
        s_txt = " ".join(str(seller_node).split())
        s_txt = re.sub(r"^\s*Seller:\s*", "", s_txt, flags=re.I).strip()
        if s_txt:
            seller_name = s_txt

    if not seller_name:
        m_js = re.search(r'"text"\s*:\s*"Seller:\s*([^"]+)"', raw_html)
        if m_js:
            seller_name = m_js.group(1).strip()

    # 2. "See other sellers" link (/sellers?pid=...)
    a_other = soup.find("a", href=re.compile(r"/sellers\?pid=", re.I))
    if a_other and a_other.get("href"):
        href = a_other["href"].strip()
        other_sellers_url = f"https://www.flipkart.com{href}" if href.startswith("/") else href
    else:
        m_href = re.search(r'"(/sellers\?pid=[A-Z0-9]+)"', raw_html, re.I)
        if m_href:
            other_sellers_url = f"https://www.flipkart.com{m_href.group(1)}"

    return seller_name, other_sellers_url


# =====================================================================
# 1. Amazon Scraper
# =====================================================================

def resolve_amazon_short_url(target: str) -> str:
    """Resolve Amazon short URLs (amzn.in, amzn.to, /d/ links) without triggering full page blocks."""
    clean = clean_url_from_text(target)
    if not any(k in clean.lower() for k in ["amzn.to", "amzn.in", "bit.ly", "tinyurl.com"]):
        return clean

    # Method 1: Fast HTTP redirect check with curl_cffi (Webshare proxy first if configured, then direct)
    proxy_candidates = [get_proxy_dict(0), None] if get_proxy_dict(0) else [None]
    for px in proxy_candidates:
        try:
            r = requests.get(
                clean,
                impersonate="chrome124",
                headers={"User-Agent": AMAZON_HEADERS["User-Agent"]},
                proxies=px,
                allow_redirects=False,
                timeout=8,
            )
            loc = r.headers.get("Location") or r.headers.get("location")
            if loc:
                return loc
        except Exception as e:
            if "402" in str(e) or "Payment Required" in str(e):
                mark_proxies_exhausted()
            logger.debug(f"curl_cffi short url check failed (proxy={bool(px)}): {e}")

    # Method 2: Standard urllib redirect handler (avoids page download / anti-bot gates)
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    try:
        opener = urllib.request.build_opener(_NoRedirect)
        req = urllib.request.Request(
            clean,
            headers={"User-Agent": AMAZON_HEADERS["User-Agent"]},
        )
        resp = opener.open(req, timeout=8)
        loc = resp.headers.get("Location")
        if loc:
            return loc
    except urllib.error.HTTPError as e:
        loc = e.headers.get("Location")
        if loc:
            return loc
    except Exception as e:
        logger.debug(f"urllib short url check failed: {e}")

    # Method 3: Fallback with allow_redirects=True + HTML canonical/dp inspection
    try:
        r = requests.get(
            clean,
            impersonate="chrome120",
            headers=AMAZON_HEADERS,
            allow_redirects=True,
            timeout=12,
        )
        if r.url and r.url != clean and "amazon." in r.url.lower():
            return r.url
        if r.status_code == 200 and r.text:
            m_dp = re.search(r"https?://(?:www\.)?amazon\.[a-z.]+/(?:[^\"'\s>]+/)?(?:dp|gp/product)/[A-Z0-9]{10}", r.text, re.IGNORECASE)
            if m_dp:
                return m_dp.group(0)
    except Exception as e:
        logger.debug(f"curl_cffi full redirect failed: {e}")

    # Method 4: Camoufox stealth fallback if short link is gated on datacenter IPs
    if CAMOUFOX_AVAILABLE:
        cam_html = fetch_page_with_camoufox(clean)
        if cam_html:
            m_dp = re.search(r"https?://(?:www\.)?amazon\.[a-z.]+/(?:[^\"'\s>]+/)?(?:dp|gp/product)/[A-Z0-9]{10}", cam_html, re.IGNORECASE)
            if m_dp:
                return m_dp.group(0)

    return clean


def extract_amazon_asin(text: str) -> Optional[str]:
    """Extract 10-character Amazon Standard Identification Number (ASIN)."""
    clean = clean_url_from_text(text)
    if re.match(r"^[A-Z0-9]{10}$", clean, re.IGNORECASE):
        return clean.upper()

    # Try resolving short links if present
    if any(k in clean.lower() for k in ["amzn.to", "amzn.in"]):
        clean = resolve_amazon_short_url(clean)

    patterns = [
        r"/dp/([A-Z0-9]{10})",
        r"/gp/product/([A-Z0-9]{10})",
        r"/product/([A-Z0-9]{10})",
        r"/gp/aw/d/([A-Z0-9]{10})",
        r"/d/([A-Z0-9]{10})",
        r"[?&]asin=([A-Z0-9]{10})",
        r"[?&]pd_rd_i=([A-Z0-9]{10})",
        r"/([A-Z0-9]{10})(?:[/?&]|$)",
    ]
    for p in patterns:
        m = re.search(p, clean, re.IGNORECASE)
        if m:
            candidate = m.group(1).upper()
            if candidate not in ["PRODUCT", "BUYING"]:
                return candidate
    return None


def parse_amazon_soup(soup: BeautifulSoup, asin: str, canonical_url: str, pincode: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Parse product title, price, currency, and image from Amazon HTML BeautifulSoup."""
    title = None
    for t_sel in ["span#productTitle", "h1#title", "span#title", "h1.a-size-large"]:
        elem = soup.select_one(t_sel)
        if elem and elem.get_text(strip=True):
            title = elem.get_text(strip=True)
            break

    if not title:
        og_title = soup.find("meta", property="og:title") or soup.find("meta", attrs={"name": "title"})
        if og_title and og_title.get("content"):
            title = og_title.get("content").replace("Amazon.in:", "").replace("Amazon.com:", "").strip()

    if not title and soup.title:
        raw_t = soup.title.get_text(strip=True)
        if raw_t and "Robot Check" not in raw_t and "Page Not Found" not in raw_t:
            title = raw_t.replace("Amazon.in:", "").replace("Amazon.com:", "").strip()

    if not title:
        return None

    # Price Extraction
    price = None
    if "amazon.in" in canonical_url:
        currency = "₹"
    elif "amazon.co.uk" in canonical_url:
        currency = "£"
    elif any(d in canonical_url for d in ["amazon.de", "amazon.fr", "amazon.it", "amazon.es"]):
        currency = "€"
    elif "amazon.co.jp" in canonical_url:
        currency = "¥"
    else:
        currency = "$"

    # Whole + Fraction
    price_whole = soup.find("span", class_="a-price-whole")
    price_fraction = soup.find("span", class_="a-price-fraction")
    if price_whole:
        p_str = price_whole.get_text(strip=True).replace(",", "").replace(".", "").strip()
        if p_str.isdigit():
            frac = price_fraction.get_text(strip=True) if price_fraction else "00"
            frac = frac if frac.isdigit() else "00"
            price = float(f"{p_str}.{frac}")

    # Selectors fallback
    if price is None:
        for selector in [
            "span.priceToPay span.a-offscreen",
            "span.apexPriceToPay span.a-offscreen",
            "div#corePrice_desktop span.a-price-whole",
            "div#corePrice_mobile_feature_div span.a-price-whole",
            "div#corePriceDisplay_desktop_feature_div span.a-price-whole",
            "span.a-price.a-text-price span.a-offscreen",
            "span#priceblock_ourprice",
            "span#priceblock_dealprice",
            "span#priceblock_saleprice",
            "span.a-price span.a-offscreen",
            "span.a-color-price",
        ]:
            elem = soup.select_one(selector)
            if elem:
                txt = elem.get_text(strip=True)
                match = re.search(r"[\d,]+(?:\.\d+)?", txt)
                if match:
                    val = float(match.group(0).replace(",", ""))
                    if val > 0:
                        price = val
                        break

    # Hidden inputs / data attributes fallback
    if price is None:
        for input_name in ["displayedPrice", "items[0][price]", "twister-plus-price-data"]:
            inp = soup.find("input", attrs={"name": input_name})
            if inp and inp.get("value"):
                m = re.search(r"[\d,]+(?:\.\d+)?", inp.get("value"))
                if m:
                    val = float(m.group(0).replace(",", ""))
                    if val > 0:
                        price = val
                        break

    # Buybox regex search fallback
    if price is None:
        price_div = soup.find("div", id=re.compile(r"corePrice|apex_desktop|desktop_unifiedPrice|buybox|mobile_unifiedPrice"))
        if price_div:
            matches = re.findall(r"[₹\$]\s*([\d,]+(?:\.\d+)?)", price_div.get_text())
            if matches:
                val = float(matches[0].replace(",", ""))
                if val > 0:
                    price = val

    # Availability / Out-of-Stock & PIN-Specific Undeliverability Detection for Amazon
    is_in_stock = True
    avail_elem = soup.find("div", id="availability") or soup.find("div", id="outOfStock") or soup.find("div", id="availabilityInsideBuyBox_feature_div")
    avail_text = avail_elem.get_text(separator=" ", strip=True).lower() if avail_elem else ""

    delivery_block_parts = []
    for d_sel in ("#mir-layout-DELIVERY_BLOCK", "#deliveryBlockMessage", "#ddmDeliveryMessage", "#exports_desktop_outOfStock_buybox_message_feature_div"):
        d_el = soup.select_one(d_sel)
        if d_el:
            delivery_block_parts.append(d_el.get_text(separator=" ", strip=True).lower())
    delivery_text = " ".join(delivery_block_parts)

    oos_keywords = [
        "currently unavailable",
        "we don't know when or if this item will be back in stock",
        "temporarily out of stock",
        "out of stock",
        "item is unavailable",
    ]
    undeliverable_keywords = [
        "cannot be shipped to your selected delivery location",
        "cannot be dispatched to your selected delivery location",
        "item cannot be shipped to",
        "cannot be delivered to",
        "not deliverable to",
        "not available for delivery to",
    ]
    if any(kw in avail_text for kw in oos_keywords):
        is_in_stock = False
    elif any(kw in delivery_text for kw in undeliverable_keywords) or any(kw in avail_text for kw in undeliverable_keywords):
        is_in_stock = False
    elif "schema.org/outofstock" in str(soup).lower():
        is_in_stock = False

    # Capture Amazon's active Glow delivery location label (e.g. "Noida 201301")
    glow_label = None
    for g_sel in ("#contextualIngressPtLabel_deliveryShortLine", "#glow-ingress-line2"):
        g_el = soup.select_one(g_sel)
        if g_el:
            g_txt = " ".join(g_el.get_text(" ", strip=True).split()).replace("\u200c", "").strip()
            if g_txt and "update location" not in g_txt.lower():
                glow_label = g_txt
                break

    # If price was not found, check page text for out of stock signals
    if price is None:
        center_col = soup.find("div", id="centerCol") or soup.find("div", id="rightCol")
        center_text = center_col.get_text(separator=" ", strip=True).lower() if center_col else ""
        if any(kw in center_text for kw in oos_keywords) or "currently unavailable" in soup.get_text().lower():
            is_in_stock = False
            price = 0.0

    if price is None:
        return None

    # Currency symbol
    sym_elem = soup.find("span", class_="a-price-symbol")
    if sym_elem and sym_elem.get_text(strip=True):
        currency = sym_elem.get_text(strip=True)

    # Image extraction
    img_elem = soup.find("img", id="landingImage") or soup.find("img", id="imgBlkFront") or soup.find("img", id="main-image")
    img_url = img_elem.get("src") if img_elem else None
    if not img_url:
        og_img = soup.find("meta", property="og:image")
        if og_img and og_img.get("content"):
            img_url = og_img.get("content")

    offers = extract_amazon_offers(soup)
    seller = extract_amazon_seller(soup)
    other_sellers_url = f"https://www.amazon.in/gp/offer-listing/{asin}" if "amazon.in" in canonical_url else f"https://www.amazon.com/gp/offer-listing/{asin}"

    return {
        "platform": "Amazon",
        "platform_badge": "📦 Amazon",
        "item_id": asin,
        "title": title,
        "price": round(price, 2) if price else 0.0,
        "currency": currency,
        "url": canonical_url,
        "image_url": img_url,
        "pincode": str(pincode or "110001"),
        "delivery_location": glow_label,
        "in_stock": is_in_stock,
        "offers": offers,
        "seller": seller,
        "other_sellers_url": other_sellers_url,
    }


def _apply_amazon_glow_pincode(
    sess: requests.Session,
    domain: str,
    pincode: Optional[str],
    initial_html: str,
    referer_url: str,
) -> bool:
    """Switch Amazon India delivery location to the exact 6-digit PIN via Glow address-change API."""
    pin = str(pincode or "").strip()
    if not (pin.isdigit() and len(pin) == 6 and "amazon.in" in domain.lower()):
        return False

    try:
        # Skip if page already reflects this PIN in Glow ingress
        if re.search(rf"(?:Deliver(?:ing)? to|glow-ingress-line2[^>]*>)[^<]{{0,40}}\b{re.escape(pin)}\b", initial_html, re.IGNORECASE):
            return False

        raw = _html.unescape(initial_html)
        m_glow = re.search(
            r'ajaxHeaders["\']\s*:\s*\{\s*["\']anti-csrftoken-a2z["\']\s*:\s*["\']([^"\']+)["\']',
            raw,
        )
        if not m_glow:
            return False

        glow_token = m_glow.group(1)
        modal_url = (
            f"https://www.{domain}/portal-migration/hz/glow/get-rendered-address-selections"
            "?deviceType=desktop&pageType=Detail&storeContext=pc&actionSource=desktop-modal"
        )
        r_modal = sess.get(
            modal_url,
            headers={
                "anti-csrftoken-a2z": glow_token,
                "x-requested-with": "XMLHttpRequest",
                "referer": referer_url,
            },
            timeout=10,
        )
        post_token = glow_token
        if r_modal.status_code == 200 and r_modal.text:
            m_post_tok = re.search(r'CSRF_TOKEN\s*:\s*["\']([^"\']+)["\']', r_modal.text)
            if m_post_tok:
                post_token = m_post_tok.group(1)

        r_post = sess.post(
            f"https://www.{domain}/portal-migration/hz/glow/address-change?actionSource=glow",
            data={
                "locationType": "LOCATION_INPUT",
                "zipCode": pin,
                "storeContext": "generic",
                "deviceType": "web",
                "pageType": "Detail",
                "actionSource": "glow",
            },
            headers={
                "anti-csrftoken-a2z": post_token,
                "x-requested-with": "XMLHttpRequest",
                "referer": referer_url,
            },
            timeout=10,
        )
        if r_post.status_code == 200 and ('"isAddressUpdated":1' in r_post.text or '"successful":1' in r_post.text):
            logger.debug(f"Amazon Glow PIN switched cleanly to {pin}")
            return True
    except Exception as e:
        logger.debug(f"Amazon Glow PIN switch failed for {pin}: {e}")
    return False


def fetch_amazon_product(url_or_asin: str, pincode: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Fetch live product details from Amazon with buy-box verification and Camoufox stealth escalation."""
    clean_target = clean_url_from_text(url_or_asin)
    try:
        # Resolve short link (amzn.in or amzn.to)
        if any(k in clean_target.lower() for k in ["amzn.to", "amzn.in"]):
            clean_target = resolve_amazon_short_url(clean_target)

        asin = extract_amazon_asin(clean_target)
        if not asin:
            logger.error(f"Could not extract ASIN from {clean_target}")
            return None

        m_dom = re.search(r"(amazon\.[a-z.]+)", clean_target.lower())
        domain = m_dom.group(1) if m_dom else ("amazon.com" if "amazon.com" in clean_target.lower() else "amazon.in")
        canonical_url = f"https://www.{domain}/dp/{asin}"
        mobile_url = f"https://www.{domain}/gp/aw/d/{asin}"

        # 1. Primary: Try direct + Webshare rotating proxies with Session Cookie Warmup & native TLS headers
        pool = _get_proxy_pool()
        session_configs: List[tuple] = [
            (None, "chrome124", None),
            (None, "edge101", None),
            (None, "safari17_0", None),
        ]
        if pool:
            # Rotate through Webshare gateway + up to 2 direct proxies with native Chrome headers
            session_configs.append((get_proxy_dict(0), "chrome124", None))
            if len(pool) > 1:
                session_configs.append((get_proxy_dict(1), "chrome124", None))
            if len(pool) > 2:
                session_configs.append((get_proxy_dict(2), "chrome120", None))

        for px, imp, hdrs in session_configs:
            if px and "@" in str(px.get("http", "")) and time.time() < _PROXY_EXHAUSTED_UNTIL:
                continue
            try:
                sess = requests.Session(impersonate=imp, proxies=px)
                # Warm up session cookies to avoid cold-hit Amazon bot/CAPTCHA gates
                try:
                    sess.get(f"https://www.{domain}/robots.txt", headers=hdrs, timeout=8)
                except Exception:
                    pass

                # Prefer desktop canonical URL first when switching Amazon India PIN via Glow
                want_glow = bool(pincode and str(pincode).strip().isdigit() and len(str(pincode).strip()) == 6 and "amazon.in" in domain)
                url_order = (canonical_url, mobile_url) if want_glow else (mobile_url, canonical_url)

                for target_url in url_order:
                    r = sess.get(target_url, headers=hdrs, timeout=15)
                    if r.status_code == 200:
                        if "api-services-support@amazon.com" in r.text or "validateCaptcha" in r.text:
                            logger.warning(f"Amazon CAPTCHA on {target_url} ({imp}, proxy={bool(px)}), trying next profile...")
                            continue
                        page_html = r.text
                        if want_glow and target_url == canonical_url:
                            if _apply_amazon_glow_pincode(sess, domain, pincode, page_html, canonical_url):
                                r_loc = sess.get(canonical_url, headers=hdrs, timeout=15)
                                if r_loc.status_code == 200 and "validateCaptcha" not in r_loc.text:
                                    page_html = r_loc.text
                        soup = BeautifulSoup(page_html, "html.parser")
                        parsed = parse_amazon_soup(soup, asin, canonical_url, pincode=pincode)
                        if parsed:
                            return parsed
                        logger.debug(f"Amazon soft-block/incomplete HTML on {target_url} ({imp}, proxy={bool(px)})...")
                    elif r.status_code in [429, 503]:
                        time.sleep(0.8)
            except Exception as req_err:
                if "402" in str(req_err) or "Payment Required" in str(req_err):
                    mark_proxies_exhausted()
                logger.debug(f"Amazon session attempt failed ({imp}, proxy={bool(px)}): {req_err}")
                time.sleep(0.4)

        # 2. Automated Secondary Fallback: Camoufox stealth browser (bypasses WAF & solves challenges)
        if CAMOUFOX_AVAILABLE:
            logger.info(f"curl_cffi blocked or incomplete for Amazon ({asin}). Escalating to Camoufox stealth browser...")
            for cam_target in [canonical_url, mobile_url]:
                cam_html = fetch_page_with_camoufox(cam_target, pincode=pincode)
                if cam_html:
                    soup = BeautifulSoup(cam_html, "html.parser")
                    parsed = parse_amazon_soup(soup, asin, canonical_url, pincode=pincode)
                    if parsed:
                        logger.info(f"✅ Camoufox successfully resolved Amazon product #{asin}!")
                        return parsed

        logger.error(f"Could not extract Amazon details for ASIN {asin} across all engines")
        return None
    except Exception as e:
        logger.error(f"Error scraping Amazon: {e}")
        return None

# =====================================================================
# 2. Flipkart Scraper
# =====================================================================

def resolve_flipkart_url(target: str) -> tuple:
    """Resolve Flipkart app short links (dl.flipkart.com/s/...) to canonical desktop URLs and extract context price."""
    import urllib.parse
    import base64
    clean = clean_url_from_text(target)
    ctx_price = None

    if any(k in clean.lower() for k in ("dl.flipkart.com", "/s/", "fkrt.co", "fkrt.it", "fkrt.in", "fkrt.cc")):
        for _ in range(2):
            try:
                r = requests.get(clean, impersonate="chrome120", allow_redirects=False, timeout=10)
                loc = r.headers.get("Location") or r.headers.get("location")
                if not loc:
                    break
                clean = urllib.parse.urljoin(clean, loc)
                if "flipkart.com/dl" not in clean.lower() and "fkrt." not in clean.lower() and "/s/" not in clean.lower():
                    break
            except Exception as e:
                logger.debug(f"Flipkart redirect resolve failed: {e}")
                break

    # Unwrap malformed nested Flipkart URLs in Location headers (e.g. dl.flipkart.com/dlhttp://m.flipkart.com/...)
    scheme_match = re.match(r"^https?://", clean, re.IGNORECASE)
    tail_idx = scheme_match.end() if scheme_match else 0
    m_nested = re.search(r"https?:/+(?:www\.|m\.|dl\.)?flipkart\.com(/.*)", clean[tail_idx:], re.IGNORECASE)
    if m_nested:
        clean = "https://www.flipkart.com" + m_nested.group(1)

    # Extract displayPrice from ctx if present in query parameters
    try:
        parsed = urllib.parse.urlparse(clean)
        qs = urllib.parse.parse_qs(parsed.query)
        if "ctx" in qs:
            d_ctx = json.loads(base64.b64decode(qs["ctx"][0]).decode("utf-8", errors="ignore"))
            dp = d_ctx.get("displayPrice")
            if dp and str(dp).replace(".", "").isdigit():
                ctx_price = float(dp)
    except Exception:
        pass

    # Convert mobile/app dl links to standard desktop domain
    clean = (
        clean.replace("dl.flipkart.com/dl/", "www.flipkart.com/")
        .replace("dl.flipkart.com/", "www.flipkart.com/")
        .replace("m.flipkart.com/", "www.flipkart.com/")
    )

    # Strip noisy app/hyperlocal query params that degrade desktop rendering, but preserve pid
    try:
        parsed = urllib.parse.urlparse(clean)
        path = re.sub(r"^/dl(?=/|$)", "", parsed.path or "", flags=re.IGNORECASE) or "/"
        qs = urllib.parse.parse_qs(parsed.query)
        pid = qs.get("pid", [None])[0]
        if pid:
            clean = f"https://www.flipkart.com{path}?pid={pid}"
        else:
            clean = f"https://www.flipkart.com{path}"
    except Exception:
        pass

    return clean, ctx_price


def extract_flipkart_id(url: str) -> str:
    """Extract unique product identifier or clean URL for Flipkart."""
    pid_match = re.search(r"pid=([A-Z0-9]+)", url, re.IGNORECASE)
    if pid_match:
        return pid_match.group(1).upper()
    itm_match = re.search(r"/p/(itm[a-zA-Z0-9]+)", url)
    if itm_match:
        return itm_match.group(1)
    return "FLIPKART_ITEM"


def parse_flipkart_soup(soup: BeautifulSoup, url: str, pincode: Optional[str] = None, fallback_price: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Parse product title, price, currency, image, and item ID from Flipkart HTML."""
    # Title
    title = None
    for sel in ["span.VU-ZEz", "span.B_NuCI", "h1 span", "h1"]:
        elem = soup.select_one(sel)
        if elem and elem.get_text(strip=True):
            cand = elem.get_text(strip=True)
            if "..." not in cand:
                title = cand
                break

    if not title and soup.title and soup.title.string:
        raw_t = soup.title.string
        for suff in ["Price in India - Buy", "Online at Best Price in India - Flipkart", "Price in India", "Flipkart.com"]:
            if suff in raw_t:
                raw_t = raw_t.split(suff)[0].strip(" -:")
        if len(raw_t) > 5:
            title = raw_t

    if not title:
        og_title = soup.find("meta", property="og:title")
        if og_title and og_title.get("content"):
            title = og_title.get("content").split("Price in India")[0].strip(" -:")

    if title:
        for trim in ["...more", "... more", "..."]:
            if title.endswith(trim):
                title = title[:-len(trim)].strip()

    if not title:
        return None

    # Price
    price = None
    p_elem = soup.select_one("div.Nx9bqj") or soup.select_one("div._30jeq3") or soup.select_one("div.C_ph35")
    if p_elem:
        m = re.search(r"[\d,]+", p_elem.get_text())
        if m:
            price = float(m.group(0).replace(",", ""))

    # Primary Structured Fallback: application/ld+json Product.offers.price (immune to CSS renames)
    if price is None:
        ld_fields = _extract_ld_product_fields(soup)
        if ld_fields.get("price") and float(ld_fields["price"]) > 10:
            price = float(ld_fields["price"])

    # Fallback A: Search inside window.__INITIAL_STATE__
    if price is None:
        idx = str(soup).find("window.__INITIAL_STATE__")
        if idx != -1:
            m_p = re.findall(r'"(?:finalPrice|specialPrice|sellingPrice)":\s*(\d+)', str(soup)[idx:idx+800000])
            if m_p:
                for cand in m_p:
                    v = float(cand)
                    if v > 10:
                        price = v
                        break

    # Fallback B: JSON schema price
    if price is None:
        m_schema = re.findall(r'"price":\s*(\d+)', str(soup))
        if m_schema:
            for cand in m_schema:
                v = float(cand)
                if v > 10:
                    price = v
                    break

    # Fallback C: Visible text nodes matching ₹
    if price is None:
        for text_node in soup.find_all(string=re.compile(r"₹\s*[\d,]+")):
            p_text = text_node.strip()
            if any(w in p_text.lower() for w in ["protect", "fee", "emi", "buy at", "pay", "off"]):
                continue
            m = re.search(r"₹\s*([\d,]+)", p_text)
            if m:
                val = float(m.group(1).replace(",", ""))
                if val > 10:
                    price = val
                    break

    # Fallback D: displayPrice from short-link query context
    if price is None and fallback_price and fallback_price > 10:
        price = fallback_price

    # Flipkart Availability / Out-of-Stock Detection
    is_in_stock = True
    soup_str = str(soup)
    page_text = soup.get_text(separator=" ").lower()

    if '"availability":"out_of_stock"' in soup_str.lower() or '"listingstatus":"out_of_stock"' in soup_str.lower() or '"productstatus":"out_of_stock"' in soup_str.lower():
        is_in_stock = False
    elif "schema.org/outofstock" in soup_str.lower():
        is_in_stock = False
    elif any(term in page_text for term in ["currently out of stock", "sold out", "item is out of stock", "notify me when available"]):
        is_in_stock = False

    # Check button tags
    if is_in_stock:
        for btn in soup.find_all(["button", "a", "div"]):
            btn_text = btn.get_text(strip=True).upper()
            if btn_text in ["NOTIFY ME", "CURRENTLY OUT OF STOCK", "SOLD OUT"]:
                is_in_stock = False
                break

    # If out of stock and price was not found, set to 0.0
    if not is_in_stock and price is None:
        price = 0.0

    if price is None:
        return None

    # Image
    img_url = None
    img_matches = re.findall(r"https://rukminim\d*\.flixcart\.com/image/[^\"\'\s]+", str(soup))
    if img_matches:
        img_url = img_matches[0]
    if not img_url:
        og_img = soup.find("meta", property="og:image")
        if og_img and og_img.get("content"):
            img_url = og_img.get("content")

    item_id = extract_flipkart_id(url)
    offers = extract_flipkart_offers(soup, soup_str)
    seller, other_sellers_url = extract_flipkart_seller(soup, soup_str)

    # Extract Flipkart WOW Deal effective price (e.g. "Buy at ₹67,741" with bank/EMI discount)
    wow_deal_price: Optional[float] = None
    if price and price > 0:
        wow_cand: Optional[float] = None
        m_buy_at = re.search(r"Buy\s+at\s*₹\s*([\d,]+)", soup.get_text(" ", strip=True), re.I)
        if m_buy_at:
            try:
                wow_cand = float(m_buy_at.group(1).replace(",", ""))
            except ValueError:
                pass
        if wow_cand is None:
            m_wow_json = (
                re.search(r'"wow[^"]{0,160}"(?:effectivePrice|buyAtPrice)"\s*:\s*(\d+(?:\.\d+)?)', soup_str, re.I)
                or re.search(r'"(?:effectivePrice|buyAtPrice)"\s*:\s*(\d+(?:\.\d+)?)[^}]{0,160}wow', soup_str, re.I)
            )
            if m_wow_json:
                try:
                    wow_cand = float(m_wow_json.group(1))
                except ValueError:
                    pass
        if wow_cand and (price * 0.4 <= wow_cand < price):
            wow_deal_price = round(wow_cand, 2)
            offers = [f"🔥 WOW Deal: Buy at ₹{wow_deal_price:,.0f} (with Bank/EMI Offer)"] + [
                o for o in offers if not str(o).startswith("🔥 WOW Deal:")
            ]

    return {
        "platform": "Flipkart",
        "platform_badge": "🛍️ Flipkart",
        "item_id": item_id,
        "title": title,
        "price": round(price, 2) if price else 0.0,
        "wow_deal_price": wow_deal_price,
        "currency": "₹",
        "url": url,
        "image_url": img_url,
        "pincode": str(pincode or "110001"),
        "in_stock": is_in_stock,
        "offers": offers,
        "seller": seller,
        "other_sellers_url": other_sellers_url,
    }


def fetch_flipkart_product(url: str, pincode: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Fetch live product details from Flipkart with TLS profile rotation and Camoufox escalation."""
    clean_target, ctx_price = resolve_flipkart_url(url)
    try:
        # 1. Primary: Fast TLS curl_cffi fetch rotating across native browser profiles
        hdrs = get_headers_for_pincode(pincode)
        hdrs["X-User-Pincode"] = str(pincode or "110001").strip()
        for imp in ("chrome124", "edge101", "chrome120"):
            try:
                res = requests.get(clean_target, impersonate=imp, headers=hdrs, allow_redirects=True, timeout=20)
                if res.status_code == 200:
                    soup = BeautifulSoup(res.text, "html.parser")
                    parsed = parse_flipkart_soup(soup, res.url, pincode=pincode, fallback_price=ctx_price)
                    if parsed:
                        return parsed
                elif res.status_code in (403, 429, 503):
                    time.sleep(0.5)
            except Exception as imp_err:
                logger.debug(f"Flipkart fetch attempt failed ({imp}): {imp_err}")

        # 2. Automated Secondary Fallback: Camoufox stealth browser
        if CAMOUFOX_AVAILABLE:
            logger.info(f"curl_cffi failed on Flipkart. Escalating to Camoufox stealth browser...")
            cam_html = fetch_page_with_camoufox(clean_target, pincode=pincode)
            if cam_html:
                soup = BeautifulSoup(cam_html, "html.parser")
                parsed = parse_flipkart_soup(soup, clean_target, pincode=pincode, fallback_price=ctx_price)
                if parsed:
                    logger.info(f"✅ Camoufox successfully resolved Flipkart product!")
                    return parsed

        logger.error(f"Could not extract Flipkart details for {clean_target}")
        return None
    except Exception as e:
        logger.error(f"Error scraping Flipkart: {e}")
        return None

# =====================================================================
# 3. JioMart Scraper
# =====================================================================

def fetch_jiomart_product(url: str, pincode: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Fetch live product details from JioMart with user pincode."""
    clean_target = clean_url_from_text(url)
    try:
        hdrs = get_headers_for_pincode(pincode)
        res = requests.get(clean_target, impersonate="chrome120", headers=hdrs, allow_redirects=True, timeout=20)
        if res.status_code != 200:
            logger.error(f"JioMart HTTP {res.status_code} for {clean_target}")
            return None

        soup = BeautifulSoup(res.text, "html.parser")
        title, price, img_url, item_id = None, None, None, None

        # 1. Check JSON-LD Product schema
        for s in soup.find_all("script", type="application/ld+json"):
            try:
                d = json.loads(s.string)
                if isinstance(d, dict) and d.get("@type") == "Product":
                    if not title and d.get("name"):
                        title = d.get("name")
                    if not img_url and d.get("image"):
                        img = d.get("image")
                        img_url = img[0] if isinstance(img, list) else img
            except Exception:
                pass

        # 2. Check window.APP_DATA Redux state
        idx = res.text.find("window.APP_DATA")
        if idx != -1:
            brace_start = res.text.find("{", idx)
            depth = 0
            json_str = None
            for i in range(brace_start, len(res.text)):
                if res.text[i] == "{":
                    depth += 1
                elif res.text[i] == "}":
                    depth -= 1
                    if depth == 0:
                        json_str = res.text[brace_start:i+1]
                        break
            if json_str:
                cleaned = re.sub(r':\s*undefined\b', ':null', json_str)
                try:
                    data = json.loads(cleaned)
                    pd = data.get("reduxData", {}).get("catalog", {}).get("product_details", {})
                    if not title and pd.get("name"):
                        title = pd.get("name")
                    if not item_id and pd.get("item_code"):
                        item_id = str(pd.get("item_code"))
                    if not img_url and pd.get("medias"):
                        img_url = pd["medias"][0].get("url")
                except Exception:
                    pass

        # 3. Extract Price: look for selling_price, final_price, price-rrp, or price-mrp
        sp_match = re.search(r'"(?:selling_price|final_price|price-rrp)"\s*:\s*"*(\d+(?:\.\d+)?)"*', res.text)
        if sp_match:
            price = float(sp_match.group(1))
        else:
            mrp_match = re.search(r'"price-mrp"\s*:\s*"*(\d+(?:\.\d+)?)"*', res.text)
            if mrp_match:
                price = float(mrp_match.group(1))

        # Fallback Title from HTML
        if not title:
            if soup.title and soup.title.string:
                title = soup.title.string.replace("Online at Best Prices in India - JioMart", "").replace("Buy ", "").strip()
            og_t = soup.find("meta", property="og:title")
            if og_t:
                title = og_t.get("content", "").strip()

        # Fallback item ID from URL
        if not item_id:
            m = re.search(r"-(\d+)(?:[/?]|$)", clean_target) or re.search(r"/(\d+)(?:[/?]|$)", clean_target)
            item_id = m.group(1) if m else "JIOMART_ITEM"

        # Availability / Out-of-Stock Detection for JioMart
        is_in_stock = True
        res_lower = res.text.lower()
        if "schema.org/outofstock" in res_lower:
            is_in_stock = False
        elif any(phrase in res_lower for phrase in ['"availability":"out_of_stock"', '"in_stock":false', '"stock_status":"out_of_stock"']):
            is_in_stock = False
        else:
            page_text = soup.get_text(separator=" ").lower()
            if any(term in page_text for term in ["out of stock", "sold out", "currently unavailable"]):
                is_in_stock = False

        if not is_in_stock and price is None:
            price = 0.0

        if not title or price is None:
            logger.warning(f"Could not extract JioMart title or price for {clean_target}")
            return None

        return {
            "platform": "JioMart",
            "platform_badge": "🟢 JioMart",
            "item_id": item_id,
            "title": title,
            "price": round(price, 2) if price else 0.0,
            "currency": "₹",
            "url": res.url,
            "image_url": img_url,
            "pincode": str(pincode or "110001"),
            "in_stock": is_in_stock,
        }
    except Exception as e:
        logger.error(f"Error scraping JioMart: {e}")
        return None


# =====================================================================
# 4. Reliance Digital Scraper
# =====================================================================

def fetch_reliancedigital_product(url: str, pincode: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Fetch live product details from Reliance Digital with user pincode."""
    clean_target = clean_url_from_text(url)
    try:
        hdrs = get_headers_for_pincode(pincode)
        res = requests.get(clean_target, impersonate="chrome120", headers=hdrs, allow_redirects=True, timeout=20)
        if res.status_code != 200:
            logger.error(f"Reliance Digital HTTP {res.status_code} for {clean_target}")
            return None

        title, price, img_url, item_id = None, None, None, None
        offers: List[str] = []

        idx = res.text.find("window.__INITIAL_STATE__")
        if idx != -1:
            brace_start = res.text.find("{", idx)
            end_limit = res.text.find("</script>", idx)
            if end_limit == -1:
                end_limit = len(res.text)
            depth = 0
            state_str = None
            for j in range(brace_start, end_limit):
                if res.text[j] == "{":
                    depth += 1
                elif res.text[j] == "}":
                    depth -= 1
                    if depth == 0:
                        state_str = res.text[brace_start:j+1]
                        break
            if state_str:
                cleaned = re.sub(r':\s*undefined\b', ':null', state_str)
                state = json.loads(cleaned)
                pdp = state.get("productDetailsPage", {})
                prod = pdp.get("product", {})
                title = prod.get("name")
                item_id = str(prod.get("item_code", ""))
                if prod.get("medias"):
                    img_url = prod["medias"][0].get("url")

                meta_price = pdp.get("product_meta", {}).get("price", {})
                if meta_price:
                    eff = meta_price.get("effective", {}) or meta_price.get("selling", {}) or meta_price.get("marked", {})
                    if eff and "min" in eff:
                        price = float(eff["min"])
                meta_disc = pdp.get("product_meta", {}).get("discount")
                if meta_disc and str(meta_disc).strip() not in ("0", "0%", "None", ""):
                    offers.append(f"MRP Discount: {str(meta_disc).strip()}")

        # Fallbacks
        if not item_id:
            m = re.search(r"/p/(\d+)", clean_target)
            item_id = m.group(1) if m else "RD_ITEM"

        if not title:
            soup = BeautifulSoup(res.text, "html.parser")
            if soup.title and "Reliance Digital" in soup.title.string:
                title = soup.title.string.split("-")[0].strip()

        # Availability / Out-of-Stock Detection for Reliance Digital
        is_in_stock = True
        res_lower = res.text.lower()
        if '"stocklevelstatus":"outofstock"' in res_lower or '"isoutofstock":true' in res_lower:
            is_in_stock = False
        elif "schema.org/outofstock" in res_lower:
            is_in_stock = False
        elif any(term in res_lower for term in ["temporarily out of stock", "sold out", "item out of stock"]):
            is_in_stock = False

        if not is_in_stock and price is None:
            price = 0.0

        if not title or price is None:
            logger.warning(f"Could not extract Reliance Digital details for {clean_target}")
            return None

        return {
            "platform": "RelianceDigital",
            "platform_badge": "🔴 Reliance Digital",
            "item_id": item_id,
            "title": title,
            "price": round(price, 2) if price else 0.0,
            "currency": "₹",
            "url": res.url,
            "image_url": img_url,
            "pincode": str(pincode or "110001"),
            "in_stock": is_in_stock,
            "offers": offers,
        }
    except Exception as e:
        logger.error(f"Error scraping Reliance Digital: {e}")
        return None


# =====================================================================
# 5. Croma Scraper
# =====================================================================

def fetch_croma_product(url: str, pincode: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Fetch live product details from Croma with user pincode."""
    clean_target = clean_url_from_text(url)
    try:
        hdrs = get_headers_for_pincode(pincode)
        res = requests.get(clean_target, impersonate="chrome120", headers=hdrs, allow_redirects=True, timeout=20)
        if res.status_code != 200:
            logger.error(f"Croma HTTP {res.status_code} for {clean_target}")
            return None

        title, price, img_url, item_id = None, None, None, None
        offers: List[str] = []

        idx = res.text.find("window.__INITIAL_DATA__=")
        if idx != -1:
            brace_start = res.text.find("{", idx)
            end_limit = res.text.find("</script>", idx)
            if end_limit == -1:
                end_limit = len(res.text)
            depth = 0
            json_str = None
            for i in range(brace_start, end_limit):
                if res.text[i] == "{":
                    depth += 1
                elif res.text[i] == "}":
                    depth -= 1
                    if depth == 0:
                        json_str = res.text[brace_start:i+1]
                        break
            if json_str:
                cleaned = re.sub(r':\s*undefined\b', ':null', json_str)
                d = json.loads(cleaned)
                pdp = d.get("pdpReducer", {}).get("pdpData", {})
                title = pdp.get("name")
                item_id = str(pdp.get("code", ""))
                images = pdp.get("imageInfo", [])
                if images:
                    img_url = images[0].get("url")
                offers = extract_croma_offers(pdp)

                price_data = d.get("pdpPriceReducer", {}).get("pdpPriceData", {})
                sp = price_data.get("sellingPrice", {}).get("value") or price_data.get("mrp", {}).get("value")
                if sp:
                    price = float(sp)

        if not item_id:
            m = re.search(r"/p/(\d+)", clean_target)
            item_id = m.group(1) if m else "CROMA_ITEM"

        # Availability / Out-of-Stock Detection for Croma
        is_in_stock = True
        res_lower = res.text.lower()
        if '"stocklevelstatus":"outofstock"' in res_lower or '"isoutofstock":true' in res_lower or '"outofstock":true' in res_lower:
            is_in_stock = False
        elif "schema.org/outofstock" in res_lower:
            is_in_stock = False
        elif any(term in res_lower for term in ["out of stock", "sold out", "currently unavailable"]):
            is_in_stock = False

        if not is_in_stock and price is None:
            price = 0.0

        if not title or price is None:
            logger.warning(f"Could not extract Croma details for {clean_target}")
            return None

        return {
            "platform": "Croma",
            "platform_badge": "⚪ Croma",
            "item_id": item_id,
            "title": title,
            "price": round(price, 2) if price else 0.0,
            "currency": "₹",
            "url": res.url,
            "image_url": img_url,
            "pincode": str(pincode or "110001"),
            "in_stock": is_in_stock,
            "offers": offers,
        }
    except Exception as e:
        logger.error(f"Error scraping Croma: {e}")
        return None


# =====================================================================
# 6. Samsung India Scraper
# =====================================================================

def fetch_samsung_product(url: str, pincode: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Fetch live product details from Samsung India with variant resolution."""
    clean_target = clean_url_from_text(url)
    try:
        hdrs = get_headers_for_pincode(pincode)
        res = requests.get(clean_target, impersonate="chrome120", headers=hdrs, allow_redirects=True, timeout=20)
        if res.status_code != 200:
            logger.error(f"Samsung HTTP {res.status_code} for {clean_target}")
            return None

        soup = BeautifulSoup(res.text, "html.parser")
        title, price, img_url, item_id = None, None, None, None

        # Check for requested variant SKU in URL (e.g. ?SM-S928... or sm-s928...)
        url_sku_match = re.search(r"sm-[a-z0-9]+", clean_target, re.IGNORECASE)
        target_sku = url_sku_match.group(0).upper() if url_sku_match else None

        # Check JSON-LD
        for s in soup.find_all("script", type="application/ld+json"):
            try:
                data = json.loads(s.string)
                items = data if isinstance(data, list) else [data]
                for item in items:
                    t = item.get("@type")
                    if t == "Product":
                        if not title:
                            title = item.get("name")
                        if not img_url:
                            img = item.get("image")
                            img_url = img[0] if isinstance(img, list) else img
                        if not price and "offers" in item:
                            offers = item.get("offers", {})
                            if isinstance(offers, list) and offers:
                                offers = offers[0]
                            if isinstance(offers, dict):
                                p_val = offers.get("price")
                                if p_val:
                                    try:
                                        price = float(str(p_val).replace(",", ""))
                                    except (ValueError, TypeError):
                                        pass
                    elif t == "ProductGroup":
                        if not title:
                            title = item.get("name")
                        variants = item.get("hasVariant", [])
                        if variants:
                            # Try to match the exact SKU from the URL if specified
                            chosen_variant = variants[0]
                            if target_sku:
                                for v in variants:
                                    if v.get("sku") and target_sku in v.get("sku").upper():
                                        chosen_variant = v
                                        break
                            if not img_url:
                                img = chosen_variant.get("image")
                                if img and img.startswith("//"):
                                    img = "https:" + img
                                img_url = img
                            if not item_id:
                                item_id = chosen_variant.get("sku")
            except Exception:
                pass

        # Fallback price from regex if not in JSON-LD
        if price is None:
            m = re.findall(r"₹\s*([\d,]+)", res.text)
            if m:
                for cand in m:
                    val = float(cand.replace(",", ""))
                    if val > 500:
                        price = val
                        break

        # Fallback item_id from URL
        if not item_id:
            if target_sku:
                item_id = target_sku
            else:
                parts = [p for p in clean_target.rstrip("/").split("/") if p]
                item_id = parts[-1] if parts else "SAMSUNG_ITEM"

        # Fallback title
        if not title:
            if soup.title and soup.title.string:
                title = soup.title.string.split("|")[0].replace("Buy", "").strip()

        # Availability / Out-of-Stock Detection for Samsung
        is_in_stock = True
        res_lower = res.text.lower()
        if "schema.org/outofstock" in res_lower:
            is_in_stock = False
        elif any(term in res_lower for term in ["out of stock", "sold out", "currently unavailable"]):
            is_in_stock = False

        if not is_in_stock and price is None:
            price = 0.0

        if not title or price is None:
            logger.warning(f"Could not extract Samsung details for {clean_target}")
            return None

        return {
            "platform": "Samsung",
            "platform_badge": "🌌 Samsung",
            "item_id": item_id,
            "title": title,
            "price": round(price, 2) if price else 0.0,
            "currency": "₹",
            "url": res.url,
            "image_url": img_url,
            "pincode": str(pincode or "110001"),
            "in_stock": is_in_stock,
        }
    except Exception as e:
        logger.error(f"Error scraping Samsung: {e}")
        return None


# =====================================================================
# 7. Myntra Scraper
# =====================================================================

def extract_myntra_id(url: str) -> str:
    """Extract style ID from Myntra URL."""
    m = re.search(r"/(\d+)(?:/buy|[/?]|$)", url)
    return m.group(1) if m else "MYNTRA_ITEM"


def parse_myntra_soup(soup: BeautifulSoup, raw_html: str, url: str, pincode: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Parse product title, price, currency, image, and item ID from Myntra HTML."""
    title, price, item_id, img_url = None, None, None, None
    in_stock = True
    stock_determined = False

    # 1. Search inside window.__myx script
    idx = raw_html.find("window.__myx = ")
    if idx != -1:
        brace_start = raw_html.find("{", idx)
        depth = 0
        myx_str = None
        for i in range(brace_start, len(raw_html)):
            if raw_html[i] == "{":
                depth += 1
            elif raw_html[i] == "}":
                depth -= 1
                if depth == 0:
                    myx_str = raw_html[brace_start:i+1]
                    break
        if myx_str:
            try:
                d = json.loads(myx_str)
                pdp = d.get("pdpData", {})
                title = pdp.get("name")
                p_dict = pdp.get("price", {})
                if p_dict:
                    val = p_dict.get("discounted") or p_dict.get("mrp")
                    if val:
                        price = float(val)
                item_id = str(pdp.get("id"))
                albums = pdp.get("media", {}).get("albums", [])
                if albums:
                    imgs = albums[0].get("images", [])
                    if imgs:
                        img_url = imgs[0].get("src")
                        if "($height)" in img_url:
                            img_url = img_url.replace("($height)", "720").replace("($width)", "540").replace("($qualityPercentage)", "90")
                sizes = pdp.get("sizes", [])
                if sizes:
                    in_stock = any(s.get("available") for s in sizes)
                    stock_determined = True
                elif "inStock" in pdp:
                    in_stock = bool(pdp.get("inStock"))
                    stock_determined = True
            except Exception:
                pass

    # 2. JSON-LD Fallback
    if not title or price is None or not stock_determined:
        for s in soup.find_all("script", type="application/ld+json"):
            try:
                ld = json.loads(s.string)
                if isinstance(ld, dict) and ld.get("@type") == "Product":
                    if not title:
                        title = ld.get("name")
                    if not img_url:
                        img = ld.get("image")
                        img_url = img[0] if isinstance(img, list) else img
                    if "offers" in ld:
                        offers = ld.get("offers", {})
                        if isinstance(offers, dict):
                            if price is None and offers.get("price"):
                                price = float(offers["price"])
                            if not stock_determined and "availability" in offers:
                                in_stock = "outofstock" not in str(offers.get("availability")).lower()
                                stock_determined = True
            except Exception:
                pass

    # Fallbacks from DOM
    if not item_id:
        item_id = extract_myntra_id(url)
    if not title:
        h1 = soup.select_one("h1.pdp-title") or soup.select_one("h1")
        if h1:
            title = h1.get_text(strip=True)
    if not img_url:
        img_tag = soup.select_one("div.image-grid-image") or soup.find("meta", property="og:image")
        if img_tag:
            img_url = img_tag.get("style", "") if img_tag.name == "div" else img_tag.get("content")
            if img_url and "url(" in img_url:
                m_u = re.search(r'url\("?([^"\)]+)"?\)', img_url)
                if m_u:
                    img_url = m_u.group(1)

    if not stock_determined:
        visible_text = soup.get_text(" ", strip=True).lower()
        if "this product is currently out of stock" in visible_text or "sold out" in visible_text:
            in_stock = False

    if not in_stock and price is None:
        price = 0.0

    if not title or price is None:
        return None

    return {
        "platform": "Myntra",
        "platform_badge": "🔴 Myntra",
        "item_id": item_id,
        "title": title,
        "price": round(price, 2) if price else 0.0,
        "currency": "₹",
        "url": url,
        "image_url": img_url,
        "pincode": str(pincode or "110001"),
        "in_stock": in_stock,
    }


def fetch_myntra_product(url: str, pincode: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Fetch live product details from Myntra with pincode support."""
    clean_target = clean_url_from_text(url)
    try:
        hdrs = get_headers_for_pincode(pincode)
        res = requests.get(clean_target, impersonate="chrome124", headers=hdrs, allow_redirects=True, timeout=20)
        if res.status_code == 200:
            soup = BeautifulSoup(res.text, "html.parser")
            parsed = parse_myntra_soup(soup, res.text, res.url, pincode=pincode)
            if parsed:
                return parsed

        # Secondary Camoufox fallback
        if CAMOUFOX_AVAILABLE:
            logger.info(f"curl_cffi failed on Myntra. Escalating to Camoufox stealth browser...")
            cam_html = fetch_page_with_camoufox(clean_target, pincode=pincode)
            if cam_html:
                soup = BeautifulSoup(cam_html, "html.parser")
                parsed = parse_myntra_soup(soup, cam_html, clean_target, pincode=pincode)
                if parsed:
                    return parsed

        return None
    except Exception as e:
        logger.error(f"Error scraping Myntra: {e}")
        return None


# =====================================================================
# 8. Nykaa Scraper
# =====================================================================

def extract_nykaa_id(url: str) -> str:
    """Extract product ID / SKU from Nykaa URL."""
    m = re.search(r"/p/(\d+)", url)
    return m.group(1) if m else "NYKAA_ITEM"


def parse_nykaa_soup(soup: BeautifulSoup, raw_html: str, url: str, pincode: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Parse product title, price, currency, image, and item ID from Nykaa HTML."""
    title, price, item_id, img_url = None, None, None, None
    in_stock = True
    stock_determined = False

    # 1. Check window.__PRELOADED_STATE__
    idx = raw_html.find("window.__PRELOADED_STATE__")
    if idx != -1:
        brace_start = raw_html.find("{", idx)
        depth = 0
        ny_str = None
        for i in range(brace_start, len(raw_html)):
            if raw_html[i] == "{":
                depth += 1
            elif raw_html[i] == "}":
                depth -= 1
                if depth == 0:
                    ny_str = raw_html[brace_start:i+1]
                    break
        if ny_str:
            try:
                d = json.loads(ny_str)
                prod = d.get("productPage", {}).get("product", {})
                title = prod.get("title") or prod.get("name")
                val = prod.get("finalPrice") or prod.get("offerPrice") or prod.get("discountedPrice") or prod.get("mrp")
                if val:
                    price = float(val)
                item_id = str(prod.get("id") or prod.get("sku") or "")
                img_url = prod.get("imageUrl")
                if "inStock" in prod:
                    in_stock = bool(prod.get("inStock"))
                    stock_determined = True
            except Exception:
                pass

    # 2. JSON-LD Fallback
    if not title or price is None or not stock_determined:
        for s in soup.find_all("script", type="application/ld+json"):
            try:
                ld = json.loads(s.string)
                if isinstance(ld, dict) and ld.get("@type") == "Product":
                    if not title:
                        title = ld.get("name")
                    if not img_url:
                        img = ld.get("image")
                        img_url = img[0] if isinstance(img, list) else img
                    if "offers" in ld:
                        offers = ld.get("offers", {})
                        if isinstance(offers, dict):
                            if price is None and offers.get("price"):
                                price = float(offers["price"])
                            if not stock_determined and "availability" in offers:
                                in_stock = "outofstock" not in str(offers.get("availability")).lower()
                                stock_determined = True
            except Exception:
                pass

    # Fallbacks from DOM
    if not item_id:
        item_id = extract_nykaa_id(url)
    if not title:
        h1 = soup.select_one("h1")
        if h1:
            title = h1.get_text(strip=True)
    if not img_url:
        og_img = soup.find("meta", property="og:image")
        if og_img and og_img.get("content"):
            img_url = og_img.get("content")

    if not stock_determined:
        visible_text = soup.get_text(" ", strip=True).lower()
        if "currently out of stock" in visible_text or "sold out" in visible_text:
            in_stock = False

    if not in_stock and price is None:
        price = 0.0

    if not title or price is None:
        return None

    return {
        "platform": "Nykaa",
        "platform_badge": "🌸 Nykaa",
        "item_id": item_id,
        "title": title,
        "price": round(price, 2) if price else 0.0,
        "currency": "₹",
        "url": url,
        "image_url": img_url,
        "pincode": str(pincode or "110001"),
        "in_stock": in_stock,
    }


def fetch_nykaa_product(url: str, pincode: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Fetch live product details from Nykaa with pincode support."""
    clean_target = clean_url_from_text(url)
    try:
        hdrs = get_headers_for_pincode(pincode)
        res = requests.get(clean_target, impersonate="chrome124", headers=hdrs, allow_redirects=True, timeout=20)
        if res.status_code == 200:
            soup = BeautifulSoup(res.text, "html.parser")
            parsed = parse_nykaa_soup(soup, res.text, res.url, pincode=pincode)
            if parsed:
                return parsed

        # Secondary Camoufox fallback
        if CAMOUFOX_AVAILABLE:
            logger.info(f"curl_cffi failed on Nykaa. Escalating to Camoufox stealth browser...")
            cam_html = fetch_page_with_camoufox(clean_target, pincode=pincode)
            if cam_html:
                soup = BeautifulSoup(cam_html, "html.parser")
                parsed = parse_nykaa_soup(soup, cam_html, clean_target, pincode=pincode)
                if parsed:
                    return parsed

        return None
    except Exception as e:
        logger.error(f"Error scraping Nykaa: {e}")
        return None


# =====================================================================
# 9. Tira Beauty Scraper
# =====================================================================

def extract_tira_id(url: str) -> str:
    """Extract product ID / slug from Tira URL."""
    m = re.search(r"-(\d+)(?:[/?]|$)", url) or re.search(r"/product/([a-zA-Z0-9_-]+)", url)
    return m.group(1) if m else "TIRA_ITEM"


def parse_tira_soup(soup: BeautifulSoup, raw_html: str, url: str, pincode: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Parse product title, price, currency, image, and item ID from Tira HTML."""
    title, price, item_id, img_url = None, None, None, None
    in_stock = True
    stock_determined = False

    # 1. Check JSON-LD Product Schema
    for s in soup.find_all("script", type="application/ld+json"):
        try:
            ld = json.loads(s.string)
            if isinstance(ld, dict) and ld.get("@type") == "Product":
                if not title:
                    title = ld.get("name")
                if not item_id:
                    item_id = str(ld.get("productID") or ld.get("sku") or "")
                offers = ld.get("offers", {})
                if isinstance(offers, dict):
                    if offers.get("price"):
                        price = float(offers["price"])
                    if "availability" in offers:
                        in_stock = "outofstock" not in str(offers.get("availability")).lower()
                        stock_determined = True
                img = ld.get("image")
                if img and not img_url:
                    img_url = img[0] if isinstance(img, list) else img
        except Exception:
            pass

    # 2. Check window.APP_DATA (Reliance Retail Redux state)
    idx = raw_html.find("window.APP_DATA")
    if idx != -1:
        brace_start = raw_html.find("{", idx)
        depth = 0
        tira_str = None
        for i in range(brace_start, len(raw_html)):
            if raw_html[i] == "{":
                depth += 1
            elif raw_html[i] == "}":
                depth -= 1
                if depth == 0:
                    tira_str = raw_html[brace_start:i+1]
                    break
        if tira_str:
            try:
                cleaned = re.sub(r':\s*undefined\b', ':null', tira_str)
                d = json.loads(cleaned)
                pd = d.get("reduxData", {}).get("catalog", {}).get("product_details", {})
                if not title and pd.get("name"):
                    title = pd.get("name")
                if not item_id and pd.get("item_code"):
                    item_id = str(pd.get("item_code"))
                if not img_url and pd.get("medias"):
                    img_url = pd["medias"][0].get("url")
            except Exception:
                pass

    if price is None:
        sp_match = re.search(r'"(?:selling_price|final_price|price-effective|effective)"\s*:\s*"*(\d+(?:\.\d+)?)"*', raw_html)
        if sp_match:
            price = float(sp_match.group(1))

    if not item_id:
        item_id = extract_tira_id(url)

    if not title:
        h1 = soup.select_one("h1")
        if h1:
            title = h1.get_text(strip=True)

    if not img_url:
        og_img = soup.find("meta", property="og:image")
        if og_img and og_img.get("content"):
            img_url = og_img.get("content")

    if not stock_determined:
        visible_text = soup.get_text(" ", strip=True).lower()
        if "currently out of stock" in visible_text or "sold out" in visible_text:
            in_stock = False

    if not in_stock and price is None:
        price = 0.0

    if not title or price is None:
        return None

    return {
        "platform": "Tira",
        "platform_badge": "✨ Tira",
        "item_id": item_id,
        "title": title,
        "price": round(price, 2) if price else 0.0,
        "currency": "₹",
        "url": url,
        "image_url": img_url,
        "pincode": str(pincode or "110001"),
        "in_stock": in_stock,
    }


def fetch_tira_product(url: str, pincode: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Fetch live product details from Tira Beauty with pincode support."""
    clean_target = clean_url_from_text(url)
    try:
        hdrs = get_headers_for_pincode(pincode)
        res = requests.get(clean_target, impersonate="chrome124", headers=hdrs, allow_redirects=True, timeout=20)
        if res.status_code == 200:
            soup = BeautifulSoup(res.text, "html.parser")
            parsed = parse_tira_soup(soup, res.text, res.url, pincode=pincode)
            if parsed:
                return parsed

        # Secondary Camoufox fallback
        if CAMOUFOX_AVAILABLE:
            logger.info(f"curl_cffi failed on Tira. Escalating to Camoufox stealth browser...")
            cam_html = fetch_page_with_camoufox(clean_target, pincode=pincode)
            if cam_html:
                soup = BeautifulSoup(cam_html, "html.parser")
                parsed = parse_tira_soup(soup, cam_html, clean_target, pincode=pincode)
                if parsed:
                    return parsed

        return None
    except Exception as e:
        logger.error(f"Error scraping Tira: {e}")
        return None


# =====================================================================
# 10. Meesho Scraper
# =====================================================================

def extract_meesho_id(url: str) -> str:
    """Extract unique product identifier from Meesho URL."""
    m = re.search(r"/p/([a-zA-Z0-9]+)", url)
    return m.group(1) if m else "MEESHO_ITEM"


def fetch_meesho_product(url: str, pincode: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Fetch product details from Meesho with search index resolution for Akamai bypass."""
    import urllib.parse
    clean_target = clean_url_from_text(url)
    item_id = extract_meesho_id(clean_target)

    # Extract title from URL slug if available (excluding /s/ shortlink prefix)
    m_slug = re.search(r"meesho\.com/(?!s/)([^/?]+)/p/", clean_target)
    title = None
    if m_slug:
        raw_slug = m_slug.group(1).replace("-", " ").strip()
        title = raw_slug.title()

    price = None
    img_url = None
    in_stock = True

    # 1. Primary: Direct fetch with realistic mobile browser impersonation
    try:
        hdrs = get_headers_for_pincode(pincode)
        res = requests.get(clean_target, impersonate="chrome124", headers=hdrs, allow_redirects=True, timeout=12)
        if res.status_code == 200 and "Access Denied" not in res.text:
            soup = BeautifulSoup(res.text, "html.parser")
            h1 = soup.select_one("h1")
            if h1 and h1.get_text(strip=True):
                title = h1.get_text(strip=True)
            p_elem = soup.select_one("h4") or soup.select_one("h5")
            if p_elem and "₹" in p_elem.get_text():
                m_p = re.search(r"₹\s*([\d,]+)", p_elem.get_text())
                if m_p:
                    price = float(m_p.group(1).replace(",", ""))
            og_img = soup.find("meta", property="og:image")
            if og_img and og_img.get("content"):
                img_url = og_img.get("content")
            if "out of stock" in res.text.lower() or "sold out" in res.text.lower():
                in_stock = False
    except Exception as e:
        logger.debug(f"Direct Meesho fetch failed: {e}")

    # 2. Secondary: Search Engine Cache Fallback (extracts title & live price when Akamai restricts cloud datacenter IPs)
    if price is None and m_slug:
        try:
            q = f"site:meesho.com/p/ {m_slug.group(1).replace('-', ' ')}"
            ddg_url = f"https://html.duckduckgo.com/html/?q={urllib.parse.quote(q)}"
            r_ddg = requests.get(ddg_url, impersonate="chrome124", timeout=10)
            if r_ddg.status_code == 200:
                soup = BeautifulSoup(r_ddg.text, "html.parser")
                for res in soup.select(".result"):
                    txt = res.get_text(separator=" ")
                    m_p = re.findall(r"₹\s*([\d,]+)", txt)
                    if m_p:
                        for cand in m_p:
                            v = float(cand.replace(",", ""))
                            if 10 < v < 100000:
                                price = v
                                break
                    if price:
                        t_elem = res.select_one(".result__title")
                        if t_elem:
                            raw_t = t_elem.get_text(strip=True).replace(" - Meesho", "")
                            if len(raw_t) > 5 and "Online Shopping" not in raw_t:
                                title = raw_t
                        break
        except Exception as e:
            logger.debug(f"Meesho search index fallback failed: {e}")

    if not title or title.strip() in ["S", "P", ""]:
        title = f"Meesho Product #{item_id}"

    # Prevent silently tracking an in-stock Meesho item at ₹0.00 when Akamai/WAF blocks price extraction
    if in_stock and (price is None or price <= 0):
        logger.warning(f"Could not extract a valid live price for Meesho item {item_id} (blocked by WAF/bot gate).")
        return None

    return {
        "platform": "Meesho",
        "platform_badge": "🛍️ Meesho",
        "item_id": item_id,
        "title": title,
        "price": round(price, 2) if price else 0.0,
        "currency": "₹",
        "url": clean_target,
        "image_url": img_url,
        "pincode": str(pincode or "110001"),
        "in_stock": in_stock,
    }


# =====================================================================
# 11. Savana Scraper
# =====================================================================

def extract_savana_id(url: str) -> str:
    """Extract goods ID from Savana URL."""
    m = re.search(r"details/(\d+)", url)
    return m.group(1) if m else "SAVANA_ITEM"


def parse_savana_pre_data(raw_html: str) -> Optional[Dict[str, Any]]:
    """Extract and parse window.$preData embedded JSON in Savana HTML."""
    try:
        m = re.search(r'window\.\$preData\s*=\s*(\{.+?\});', raw_html)
        if m:
            d = json.loads(m.group(1))
            detail = d.get('/n/api/intention/item/v4/detail') or d.get('/n/api/trade/intention/item/detail')
            if detail and isinstance(detail, dict):
                return detail
    except Exception as e:
        logger.debug(f"Savana preData extraction error: {e}")
    return None


def fetch_savana_product(url: str, pincode: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Fetch live product details from Savana (savana.com / sharein.savana.com)."""
    clean_target = clean_url_from_text(url)
    if "savana.com" not in clean_target.lower():
        return None
    item_id = extract_savana_id(clean_target)

    # Resolve direct web canonical details URL
    canonical_url = f"https://in.savana.com/details/{item_id}?ub_cl=in_en-IN" if item_id != "SAVANA_ITEM" else clean_target

    title = None
    price = None
    img_url = None
    in_stock = True

    # 1. Primary: Direct fetch from in.savana.com or share link with realistic browser impersonation
    for target in [canonical_url, clean_target]:
        try:
            hdrs = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            }
            res = requests.get(target, impersonate="chrome124", headers=hdrs, allow_redirects=True, timeout=15)
            if res.status_code == 200:
                detail = parse_savana_pre_data(res.text)
                if detail:
                    title = detail.get("goodsName") or detail.get("shortGoodsName")
                    p_val = detail.get("promotePrice") or detail.get("salesPrice")
                    if p_val:
                        price = float(p_val)
                    imgs = detail.get("images", [])
                    if imgs and isinstance(imgs, list):
                        img_url = imgs[0].get("originalPic") or imgs[0].get("picThumb")
                    btn_name = str(detail.get("defaultButtonName") or "").upper()
                    if btn_name in ["SOLD OUT", "OUT OF STOCK"]:
                        in_stock = False
                    break

                # Fallback: Parse OpenGraph / HTML metadata (common on sharein.savana.com)
                soup = BeautifulSoup(res.text, "html.parser")
                og_t = soup.find("meta", property="og:title")
                if og_t and og_t.get("content"):
                    title = og_t.get("content")
                elif soup.title and soup.title.string:
                    title = soup.title.string.split("|")[0].strip()

                og_i = soup.find("meta", property="og:image")
                if og_i and og_i.get("content"):
                    img_url = og_i.get("content")

                if price is not None and title:
                    break
        except Exception as e:
            logger.debug(f"Savana fetch error on {target}: {e}")

    # 2. Camoufox fallback if price was not extracted
    if (price is None or not title) and CAMOUFOX_AVAILABLE:
        try:
            cam_html = fetch_page_with_camoufox(canonical_url, pincode=pincode)
            if cam_html:
                detail = parse_savana_pre_data(cam_html)
                if detail:
                    title = detail.get("goodsName") or detail.get("shortGoodsName")
                    p_val = detail.get("promotePrice") or detail.get("salesPrice")
                    if p_val:
                        price = float(p_val)
                    imgs = detail.get("images", [])
                    if imgs and isinstance(imgs, list):
                        img_url = imgs[0].get("originalPic") or imgs[0].get("picThumb")
        except Exception as e:
            logger.debug(f"Savana Camoufox fallback error: {e}")

    if not title or (in_stock and (price is None or price <= 0)):
        return None

    return {
        "platform": "Savana",
        "platform_badge": "👗 Savana",
        "item_id": item_id,
        "title": title,
        "price": round(float(price or 0.0), 2),
        "currency": "₹",
        "url": clean_target,
        "image_url": img_url,
        "pincode": str(pincode or "110001"),
        "in_stock": in_stock,
    }


# =====================================================================
# 12–14. Quick-Commerce Scrapers (Swiggy Instamart, Blinkit, Zepto)
# =====================================================================

_PIN_COORDS: Dict[str, tuple] = {
    "110001": (28.6328, 77.2197),   # New Delhi
    "121002": (28.4089, 77.3178),   # Faridabad
    "125103": (29.0912, 75.9553),   # Hansi / Hisar region
    "127021": (28.7975, 76.1322),   # Bhiwani
    "201301": (28.5355, 77.3910),   # Noida
    "122001": (28.4595, 77.0266),   # Gurugram
    "400001": (18.9388, 72.8354),   # Mumbai
    "560001": (12.9716, 77.5946),   # Bengaluru
    "500001": (17.3850, 78.4867),   # Hyderabad
    "600001": (13.0827, 80.2707),   # Chennai
    "700001": (22.5726, 88.3639),   # Kolkata
    "411001": (18.5204, 73.8567),   # Pune
    "380001": (23.0225, 72.5714),   # Ahmedabad
    "302001": (26.9124, 75.7873),   # Jaipur
    "160001": (30.7333, 76.7794),   # Chandigarh
    "226001": (26.8467, 80.9462),   # Lucknow
}

_PREFIX_COORDS: Dict[str, tuple] = {
    "110": (28.6328, 77.2197),
    "121": (28.4089, 77.3178),
    "122": (28.4595, 77.0266),
    "125": (29.0912, 75.9553),
    "127": (28.7975, 76.1322),
    "201": (28.5355, 77.3910),
    "400": (18.9388, 72.8354),
    "411": (18.5204, 73.8567),
    "500": (17.3850, 78.4867),
    "560": (12.9716, 77.5946),
    "600": (13.0827, 80.2707),
    "700": (22.5726, 88.3639),
    "380": (23.0225, 72.5714),
    "302": (26.9124, 75.7873),
    "160": (30.7333, 76.7794),
    "226": (26.8467, 80.9462),
}


def _pincode_to_lat_lng(pincode: Optional[str]) -> tuple:
    """Resolve Indian 6-digit PIN code to approximate (lat, lng) coordinates for quick-commerce dark stores."""
    pin = re.sub(r"\D", "", str(pincode or ""))[:6]
    if pin in _PIN_COORDS:
        return _PIN_COORDS[pin]
    if len(pin) >= 3 and pin[:3] in _PREFIX_COORDS:
        return _PREFIX_COORDS[pin[:3]]
    return (28.6139, 77.2090)


def _extract_ld_product_fields(soup: BeautifulSoup) -> Dict[str, Any]:
    """Extract name, image, price, and availability from application/ld+json Product nodes."""
    out: Dict[str, Any] = {}
    for s in soup.find_all("script", type="application/ld+json"):
        raw = (s.string or "").strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue

        candidates: List[Dict[str, Any]] = []
        if isinstance(data, list):
            candidates = [d for d in data if isinstance(d, dict)]
        elif isinstance(data, dict):
            if isinstance(data.get("@graph"), list):
                candidates.extend([d for d in data["@graph"] if isinstance(d, dict)])
            candidates.append(data)

        for node in candidates:
            t_val = node.get("@type")
            is_product = (
                t_val == "Product"
                or (isinstance(t_val, list) and "Product" in t_val)
            )
            if not is_product:
                continue
            if node.get("name") and not out.get("title"):
                out["title"] = _html.unescape(str(node["name"]).strip())
            img = node.get("image")
            if img and not out.get("image_url"):
                if isinstance(img, list) and img:
                    first = img[0]
                    out["image_url"] = first.get("url") if isinstance(first, dict) else str(first)
                elif isinstance(img, dict):
                    out["image_url"] = img.get("url")
                elif isinstance(img, str):
                    out["image_url"] = img

            offers = node.get("offers")
            offer_obj = offers[0] if isinstance(offers, list) and offers else (offers if isinstance(offers, dict) else {})
            if isinstance(offer_obj, dict):
                p_raw = offer_obj.get("price") or (offer_obj.get("priceSpecification") or {}).get("price")
                if p_raw is not None:
                    try:
                        p_num = float(str(p_raw).replace(",", "").strip())
                        if p_num > 0:
                            out["price"] = p_num
                    except (TypeError, ValueError):
                        pass
                avail = str(offer_obj.get("availability") or "")
                if "outofstock" in avail.lower() or "soldout" in avail.lower():
                    out["in_stock"] = False
                elif "instock" in avail.lower():
                    out.setdefault("in_stock", True)
            if out.get("title") and out.get("price"):
                return out
    return out


def _fetch_qcom_with_fallback(
    target_urls: List[str],
    headers: Dict[str, str],
    cookies: Optional[Dict[str, str]],
    parser_fn,
    item_id: str,
    canon_url: str,
    pincode: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Try direct curl_cffi, Webshare proxies, then Camoufox stealth browser for quick-commerce links."""
    attempts: List[Optional[Dict[str, str]]] = [None]
    pool = _get_proxy_pool()
    for idx in range(min(3, len(pool))):
        px = get_proxy_dict(idx)
        if px:
            attempts.append(px)

    for target_url in target_urls:
        for px in attempts:
            if px and "@" in str(px.get("http", "")) and time.time() < _PROXY_EXHAUSTED_UNTIL:
                continue
            try:
                r = requests.get(
                    target_url,
                    impersonate="chrome124",
                    headers=headers,
                    cookies=cookies or None,
                    proxies=px,
                    allow_redirects=True,
                    timeout=15,
                )
                if r.status_code == 200 and r.text:
                    parsed = parser_fn(r.text, item_id, canon_url, pincode=pincode)
                    if parsed:
                        return parsed
            except Exception as exc:
                if "402" in str(exc) or "Payment Required" in str(exc):
                    mark_proxies_exhausted()
                logger.debug(f"Q-Com HTTP fetch failed on {target_url[:60]}: {exc}")

    if CAMOUFOX_AVAILABLE:
        for target_url in target_urls[:1]:
            try:
                cam_html = fetch_page_with_camoufox(target_url, pincode=pincode)
                if cam_html:
                    parsed = parser_fn(cam_html, item_id, canon_url, pincode=pincode)
                    if parsed:
                        return parsed
            except Exception as exc:
                logger.debug(f"Q-Com Camoufox failed on {target_url[:60]}: {exc}")
    return None


def extract_swiggy_id(url: str) -> str:
    """Extract item ID from Swiggy Instamart URL."""
    m = re.search(r"/(?:item|p)/([A-Za-z0-9_-]+)", url)
    if m:
        return m.group(1)
    import hashlib
    return "SWG_" + hashlib.md5(url.encode("utf-8")).hexdigest()[:10].upper()


def parse_swiggy_html(raw_html: str, item_id: str, url: str, pincode: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Parse Swiggy Instamart SSR HTML (LD+JSON, ___INITIAL_STATE___, OpenGraph) into product dict."""
    if not raw_html or len(raw_html) < 50:
        return None
    low = raw_html.lower()
    if ("just a moment" in low or "challenge-platform" in low) and "schema.org" not in low:
        return None

    soup = BeautifulSoup(raw_html, "html.parser")
    ld = _extract_ld_product_fields(soup)
    title = ld.get("title")
    price = ld.get("price")
    img_url = ld.get("image_url")
    in_stock = ld.get("in_stock", True)

    if not title:
        og_t = soup.find("meta", property="og:title")
        if og_t and og_t.get("content"):
            t_raw = _html.unescape(og_t["content"].strip())
            t_raw = re.sub(r"^Buy\s+", "", t_raw, flags=re.I)
            t_raw = re.sub(r"\s+Online.*At\s+Best\s+Price.*$", "", t_raw, flags=re.I)
            title = t_raw.strip()

    if not img_url:
        og_i = soup.find("meta", property="og:image")
        if og_i and og_i.get("content"):
            img_url = og_i["content"].strip()

    if price is None:
        m_init = re.search(r'"(?:offer_price|offerPrice|price)"\s*:\s*(\d+(?:\.\d+)?)', raw_html)
        if m_init:
            try:
                p_val = float(m_init.group(1))
                if p_val > 0:
                    price = p_val
            except ValueError:
                pass

    if price is None:
        og_d = soup.find("meta", property="og:description")
        desc = og_d.get("content", "") if og_d else ""
        m_desc = re.search(r"(?:Rs\.?|₹)\s*([\d,]+(?:\.\d+)?)", desc)
        if m_desc:
            try:
                price = float(m_desc.group(1).replace(",", ""))
            except ValueError:
                pass

    if re.search(r'"(?:in_stock|inStock|isAvailable)"\s*:\s*false', raw_html, re.I) or "currently unavailable" in low or "out of stock" in low and '"instock"' not in low:
        if re.search(r'"(?:in_stock|inStock|isAvailable)"\s*:\s*false', raw_html, re.I):
            in_stock = False

    if not title or (in_stock and (not price or price <= 0)):
        return None

    return {
        "platform": "Swiggy",
        "platform_badge": "🟠 Swiggy Instamart",
        "item_id": item_id,
        "title": title,
        "price": round(float(price or 0.0), 2),
        "currency": "₹",
        "url": url,
        "image_url": img_url,
        "pincode": str(pincode or "110001"),
        "in_stock": in_stock,
        "offers": [],
    }


def _build_swiggy_product_from_row(row: Dict[str, Any], fallback_item_id: str, fallback_url: str, pincode: Optional[str]) -> Optional[Dict[str, Any]]:
    """Convert a quickcommerceapi~swiggy-instamart-item-scraper dataset row into standard product dict."""
    if not isinstance(row, dict) or row.get("status") == "error":
        return None
    title = str(row.get("name") or "").strip()
    if not title:
        return None
    price_val = float(row.get("price") or row.get("mrp") or 0.0)
    in_stock = bool(row.get("available", False))
    img_url = row.get("imageUrl") or None
    item_id = str(row.get("productId") or fallback_item_id)
    canon_url = (
        f"https://www.swiggy.com/stores/instamart/item/{item_id}"
        if item_id and not item_id.startswith("SWG_")
        else (row.get("url") or fallback_url)
    )
    offers: List[str] = []
    dp = row.get("discountPercent")
    try:
        if dp and float(dp) > 0:
            offers.append(f"Instamart Discount: {round(float(dp), 1):g}% OFF")
    except (TypeError, ValueError):
        pass

    return {
        "platform": "Swiggy",
        "platform_badge": "🟠 Swiggy Instamart",
        "item_id": item_id,
        "title": title,
        "price": round(price_val, 2),
        "currency": "₹",
        "url": canon_url,
        "image_url": img_url,
        "pincode": str(pincode or row.get("pincode") or "110001"),
        "in_stock": in_stock,
        "offers": _dedupe_offers(offers),
    }


def fetch_swiggy_batch_via_apify(items: List[Dict[str, str]], pincode: str) -> Dict[str, Dict[str, Any]]:
    """Batch multiple Swiggy Instamart item IDs for a single PIN into 1 Apify run."""
    if not items or not _get_apify_token():
        return {}
    pin = re.sub(r"\D", "", str(pincode or "110001"))[:6] or "110001"
    lat, lng = _pincode_to_lat_lng(pin)
    item_ids = []
    for it in items:
        iid = str(it.get("item_id") or "")
        if not iid or iid.startswith("SWG_"):
            iid = extract_swiggy_id(it.get("url") or "")
        if iid and not iid.startswith("SWG_"):
            item_ids.append(iid)
    if not item_ids:
        return {}

    rows = _run_apify_actor_sync(
        "quickcommerceapi~swiggy-instamart-item-scraper",
        {"itemIds": item_ids, "latitude": lat, "longitude": lng, "pincode": pin},
        timeout_sec=75,
    )
    if not rows:
        return {}

    results: Dict[str, Dict[str, Any]] = {}
    for it in items:
        iid = str(it.get("item_id") or "")
        matched = next(
            (r for r in rows if str(r.get("productId") or "") == iid),
            rows[0] if len(items) == 1 and rows else None,
        )
        if matched:
            built = _build_swiggy_product_from_row(matched, iid, it.get("url") or "", pin)
            if built:
                results[iid] = built
    return results


def _fetch_swiggy_via_apify(url: str, item_id: str, pincode: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Fetch Swiggy Instamart item details via quickcommerceapi~swiggy-instamart-item-scraper Apify actor."""
    if not item_id or item_id.startswith("SWG_"):
        return None
    pin = re.sub(r"\D", "", str(pincode or "110001"))[:6] or "110001"
    lat, lng = _pincode_to_lat_lng(pin)
    rows = _run_apify_actor_sync(
        "quickcommerceapi~swiggy-instamart-item-scraper",
        {"itemIds": [item_id], "latitude": lat, "longitude": lng, "pincode": pin},
        timeout_sec=65,
    )
    if not rows:
        return None
    row = next((r for r in rows if str(r.get("productId") or "") == str(item_id)), rows[0])
    return _build_swiggy_product_from_row(row, item_id, url, pin)


def fetch_swiggy_product(url: str, pincode: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Fetch live Swiggy Instamart product details: free direct SSR first, Apify fallback if WAF-blocked."""
    clean_target = clean_url_from_text(url)
    item_id = extract_swiggy_id(clean_target)
    stores_url = (
        f"https://www.swiggy.com/stores/instamart/item/{item_id}"
        if not item_id.startswith("SWG_")
        else clean_target.replace("/instamart/item/", "/stores/instamart/item/")
    )
    lat, lng = _pincode_to_lat_lng(pincode)
    hdrs = {
        **HEADERS,
        "lat": str(lat),
        "lng": str(lng),
    }
    cookies = {
        "userLocation": urllib.parse.quote(json.dumps({"lat": lat, "lng": lng, "address": f"India {pincode or '110001'}"})),
    }
    targets = [stores_url] if stores_url == clean_target else [stores_url, clean_target]

    # 1. Free direct HTTP SSR attempt (works directly from Indian IPs)
    for t_url in targets:
        try:
            r = requests.get(
                t_url,
                impersonate="chrome124",
                headers=hdrs,
                cookies=cookies,
                allow_redirects=True,
                timeout=15,
            )
            if r.status_code == 200 and r.text:
                parsed = parse_swiggy_html(r.text, item_id, stores_url, pincode=pincode)
                if parsed:
                    return parsed
        except Exception as exc:
            logger.debug(f"Swiggy direct SSR failed on {t_url[:60]}: {exc}")

    # 2. Apify India-residential fallback when datacenter IPs hit Swiggy AWS WAF (HTTP 202)
    if _get_apify_token():
        apify_res = _fetch_swiggy_via_apify(stores_url, item_id, pincode=pincode)
        if apify_res:
            return apify_res

    # 3. Last-resort Webshare proxy / Camoufox fallback
    return _fetch_qcom_with_fallback(targets, hdrs, cookies, parse_swiggy_html, item_id, stores_url, pincode=pincode)


def extract_blinkit_id(url: str) -> str:
    """Extract product ID (prid) from Blinkit URL."""
    m = re.search(r"/(?:prid|p)/([A-Za-z0-9_-]+)", url)
    if m:
        return m.group(1)
    import hashlib
    return "BLK_" + hashlib.md5(url.encode("utf-8")).hexdigest()[:10].upper()


def parse_blinkit_html(raw_html: str, item_id: str, url: str, pincode: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Parse Blinkit HTML / embedded state / LD+JSON into product dict; reject WAF/Error pages."""
    if not raw_html or len(raw_html) < 50:
        return None
    low = raw_html.lower()
    if "<title>blinkit | error page</title>" in low or "cf-error-details" in low or ("just a moment" in low and "schema.org" not in low):
        return None

    soup = BeautifulSoup(raw_html, "html.parser")
    ld = _extract_ld_product_fields(soup)
    title = ld.get("title")
    price = ld.get("price")
    img_url = ld.get("image_url")
    in_stock = ld.get("in_stock", True)

    if not title:
        og_t = soup.find("meta", property="og:title")
        if og_t and og_t.get("content"):
            t_cand = _html.unescape(og_t["content"].strip())
            if "error page" not in t_cand.lower():
                title = re.sub(r"\s*\|\s*Blinkit.*$", "", t_cand, flags=re.I).strip()
        elif soup.title and soup.title.string and "error page" not in soup.title.string.lower():
            t_cand = re.sub(r"\s*\|\s*Blinkit.*$", "", soup.title.string.strip(), flags=re.I).strip()
            if t_cand and len(t_cand) > 3:
                title = t_cand

    if not img_url:
        og_i = soup.find("meta", property="og:image")
        if og_i and og_i.get("content"):
            img_url = og_i["content"].strip()

    if price is None:
        m_pr = re.search(r'"(?:price|selling_price|offer_price)"\s*:\s*(\d+(?:\.\d+)?)', raw_html)
        if m_pr:
            try:
                p_val = float(m_pr.group(1))
                if p_val > 0:
                    price = p_val
            except ValueError:
                pass

    if re.search(r'"(?:is_sold_out|out_of_stock)"\s*:\s*true', raw_html, re.I) or re.search(r'"inventory"\s*:\s*0\b', raw_html):
        in_stock = False

    if not title or (in_stock and (not price or price <= 0)):
        return None

    return {
        "platform": "Blinkit",
        "platform_badge": "🟡 Blinkit",
        "item_id": item_id,
        "title": title,
        "price": round(float(price or 0.0), 2),
        "currency": "₹",
        "url": url,
        "image_url": img_url,
        "pincode": str(pincode or "110001"),
        "in_stock": in_stock,
        "offers": [],
    }


def _get_apify_token() -> str:
    """Return configured Apify API token from environment variables."""
    return (
        os.getenv("apify_api")
        or os.getenv("APIFY_API_TOKEN")
        or os.getenv("APIFY_TOKEN")
        or ""
    ).strip().strip('"').strip("'")


def _run_apify_actor_sync(actor_id: str, payload: Dict[str, Any], timeout_sec: int = 65) -> Optional[List[Dict[str, Any]]]:
    """Invoke an Apify actor synchronously and return its dataset items list, or None on failure."""
    token = _get_apify_token()
    if not token:
        return None
    endpoint = f"https://api.apify.com/v2/acts/{actor_id}/run-sync-get-dataset-items?timeout={int(timeout_sec)}"
    try:
        r = requests.post(
            endpoint,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json=payload,
            timeout=int(timeout_sec) + 15,
        )
        if r.status_code in (200, 201):
            data = r.json()
            if isinstance(data, list):
                return data
            logger.debug(f"Apify {actor_id} returned non-list payload: {type(data)}")
            return None
        logger.warning(f"Apify {actor_id} HTTP {r.status_code}: {r.text[:200]}")
    except Exception as exc:
        logger.warning(f"Apify {actor_id} request error: {exc}")
    return None


_apify_usage_cache: Dict[str, Any] = {"ts": 0.0, "data": None}


def get_apify_usage_stats(force_refresh: bool = False, budget_usd: Optional[float] = None) -> Dict[str, Any]:
    """Fetch current billing period Apify USD spend from /v2/users/me/usage/monthly (cached 60 min)."""
    token = _get_apify_token()
    if budget_usd is None:
        try:
            import database
            budget_usd = float(database.get_setting("apify_monthly_budget", "4.50") or 4.50)
        except Exception:
            budget_usd = 4.50
    budget = max(0.1, float(budget_usd))

    if not token:
        return {"configured": False, "ok": False, "error": "apify_api token not configured", "budget_usd": budget, "within_budget": False}

    now = time.time()
    cached = _apify_usage_cache.get("data")
    if not force_refresh and cached and (now - float(_apify_usage_cache.get("ts") or 0)) < 3600:
        used = float(cached.get("used_usd") or 0.0)
        return {
            **cached,
            "budget_usd": round(budget, 2),
            "remaining_usd": round(max(0.0, budget - used), 4),
            "within_budget": used < budget,
        }

    try:
        r = requests.get(
            "https://api.apify.com/v2/users/me/usage/monthly",
            headers={"Authorization": f"Bearer {token}"},
            timeout=15,
        )
        if r.status_code != 200:
            return {"configured": True, "ok": False, "error": f"Apify usage API HTTP {r.status_code}", "budget_usd": budget, "within_budget": True}
        d = (r.json() or {}).get("data") or {}
        used = float(
            d.get("totalUsageCreditsUsdAfterVolumeDiscount")
            or d.get("totalUsageCreditsUsdBeforeVolumeDiscount")
            or 0.0
        )
        cycle = d.get("usageCycle") or {}
        base = {
            "configured": True,
            "ok": True,
            "used_usd": round(used, 4),
            "cycle_start": cycle.get("startAt"),
            "cycle_end": cycle.get("endAt"),
        }
        _apify_usage_cache["ts"] = now
        _apify_usage_cache["data"] = base
        return {
            **base,
            "budget_usd": round(budget, 2),
            "remaining_usd": round(max(0.0, budget - used), 4),
            "within_budget": used < budget,
        }
    except Exception as exc:
        return {"configured": True, "ok": False, "error": str(exc), "budget_usd": budget, "within_budget": True}


def is_apify_within_budget(budget_usd: float = 4.50) -> bool:
    """Return True if Apify spend is below monthly budget guard (or usage API unreachable)."""
    stats = get_apify_usage_stats(force_refresh=False, budget_usd=budget_usd)
    if stats.get("ok"):
        return bool(stats.get("within_budget", True))
    return True


def _build_blinkit_product_from_row(row: Dict[str, Any], fallback_item_id: str, fallback_url: str, pincode: Optional[str]) -> Optional[Dict[str, Any]]:
    """Convert a memo23~blinkit-scraper dataset row into standard product dict."""
    title = str(row.get("name") or "").strip()
    if not title:
        return None
    price_val = float(row.get("price") or row.get("mrp") or 0.0)
    in_stock = bool(row.get("inStock", False))
    imgs = row.get("images")
    img_url = (
        row.get("imageUrl")
        or (imgs[0] if isinstance(imgs, list) and imgs else None)
        or row.get("image")
    )
    offers: List[str] = []
    if row.get("offer"):
        offers.append(str(row["offer"]).strip())
    dp = row.get("discountPercent")
    try:
        if dp and float(dp) > 0:
            offers.append(f"Blinkit Discount: {int(round(float(dp)))}% OFF")
    except (TypeError, ValueError):
        pass

    return {
        "platform": "Blinkit",
        "platform_badge": "🟡 Blinkit",
        "item_id": str(row.get("productId") or fallback_item_id),
        "title": title,
        "price": round(price_val, 2),
        "currency": "₹",
        "url": row.get("productUrl") or fallback_url,
        "image_url": img_url,
        "pincode": str(pincode or "110001"),
        "in_stock": in_stock,
        "offers": _dedupe_offers(offers),
    }


def fetch_blinkit_batch_via_apify(items: List[Dict[str, str]], pincode: str) -> Dict[str, Dict[str, Any]]:
    """Batch multiple Blinkit product URLs for a single PIN into 1 Apify run to minimize actor start fees."""
    if not items or not _get_apify_token():
        return {}
    lat, lon = _pincode_to_lat_lng(pincode)
    start_urls = [{"url": it["url"]} for it in items if it.get("url")]
    if not start_urls:
        return {}
    rows = _run_apify_actor_sync(
        "memo23~blinkit-scraper",
        {
            "startUrls": start_urls,
            "latitude": lat,
            "longitude": lon,
            "setGeolocation": True,
            "maxItems": max(5, len(start_urls) * 2),
            "compact": False,
        },
        timeout_sec=75,
    )
    if not rows:
        return {}

    results: Dict[str, Dict[str, Any]] = {}
    for it in items:
        iid = str(it.get("item_id") or "")
        url = it.get("url") or ""
        matched = next(
            (
                r for r in rows
                if str(r.get("productId") or "") == iid
                or (iid and f"/prid/{iid}" in str(r.get("productUrl") or ""))
            ),
            None,
        )
        if not matched and len(items) == 1 and rows:
            matched = rows[0]
        if matched:
            built = _build_blinkit_product_from_row(matched, iid, url, pincode)
            if built:
                results[iid] = built
    return results


def _fetch_blinkit_via_apify(url: str, item_id: str, pincode: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Fetch Blinkit product pricing and stock via memo23~blinkit-scraper Apify actor."""
    lat, lon = _pincode_to_lat_lng(pincode)
    rows = _run_apify_actor_sync(
        "memo23~blinkit-scraper",
        {
            "startUrls": [{"url": url}],
            "latitude": lat,
            "longitude": lon,
            "setGeolocation": True,
            "maxItems": 5,
            "compact": False,
        },
        timeout_sec=65,
    )
    if not rows:
        return None

    row = next((r for r in rows if str(r.get("productId") or "") == str(item_id)), rows[0])
    return _build_blinkit_product_from_row(row, item_id, url, pincode)


def fetch_blinkit_product(url: str, pincode: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Fetch live Blinkit product details for the specified delivery pincode."""
    clean_target = clean_url_from_text(url)
    item_id = extract_blinkit_id(clean_target)
    if _get_apify_token():
        apify_res = _fetch_blinkit_via_apify(clean_target, item_id, pincode=pincode)
        if apify_res:
            return apify_res
    lat, lon = _pincode_to_lat_lng(pincode)
    hdrs = {
        **HEADERS,
        "lat": str(lat),
        "lon": str(lon),
    }
    return _fetch_qcom_with_fallback([clean_target], hdrs, None, parse_blinkit_html, item_id, clean_target, pincode=pincode)


def _build_zepto_product_from_row(matched: Dict[str, Any], fallback_item_id: str, clean_url: str, pin: str) -> Optional[Dict[str, Any]]:
    """Convert a memo23~zepto-product-scraper dataset row into standard product dict."""
    title = str(matched.get("name") or "").strip()
    if not title:
        return None
    price_val = float(matched.get("discountedPrice") or matched.get("sellingPrice") or matched.get("mrp") or 0.0)
    in_stock = bool(matched.get("inStock", False))
    imgs = matched.get("images")
    img_url = imgs[0] if isinstance(imgs, list) and imgs else matched.get("imageUrl")
    offers: List[str] = []
    try:
        if matched.get("discountPercent") and float(matched["discountPercent"]) > 0:
            offers.append(f"Zepto Discount: {int(round(float(matched['discountPercent'])))}% OFF")
        if matched.get("zeptoPassPrice") and float(matched["zeptoPassPrice"]) > 0:
            offers.append(f"Zepto Pass Price: ₹{float(matched['zeptoPassPrice']):,.2f}")
    except (TypeError, ValueError):
        pass
    return {
        "platform": "Zepto",
        "platform_badge": "🟣 Zepto",
        "item_id": str(matched.get("variantId") or fallback_item_id),
        "title": title,
        "price": round(price_val, 2),
        "currency": "₹",
        "url": matched.get("productUrl") or clean_url,
        "image_url": img_url,
        "pincode": pin,
        "in_stock": in_stock,
        "offers": _dedupe_offers(offers),
    }


def fetch_zepto_batch_via_apify(items: List[Dict[str, str]], pincode: str) -> Dict[str, Dict[str, Any]]:
    """Batch multiple Zepto URLs for a single PIN into 1 Apify run; unreturned items stay cleanly OOS."""
    if not items or not _get_apify_token():
        return {}
    pin = re.sub(r"\D", "", str(pincode or "110001"))[:6] or "110001"
    start_urls = [{"url": it["url"].split("?")[0]} for it in items if it.get("url")]
    if not start_urls:
        return {}
    rows = _run_apify_actor_sync(
        "memo23~zepto-product-scraper",
        {
            "startUrls": start_urls,
            "pincode": pin,
            "maxItems": max(5, len(start_urls) * 2),
            "compact": False,
        },
        timeout_sec=75,
    )
    if rows is None:
        return {}

    results: Dict[str, Dict[str, Any]] = {}
    for it in items:
        iid = str(it.get("item_id") or "")
        clean_url = (it.get("url") or "").split("?")[0]
        target_low = iid.lower()
        matched = next(
            (
                r for r in rows
                if str(r.get("variantId") or "").lower() == target_low
                or str(r.get("productId") or "").lower() == target_low
                or (target_low and target_low in str(r.get("productUrl") or "").lower())
            ),
            None,
        )
        if matched:
            built = _build_zepto_product_from_row(matched, iid, clean_url, pin)
            if built:
                results[iid] = built
                continue

        # Item not active at this dark store; avoid extra paid search runs during polling
        m_slug = re.search(r"/pn/([^/]+)/", clean_url, re.I)
        slug_title = m_slug.group(1).replace("-", " ").strip().title() if m_slug else f"Zepto Item {iid}"
        results[iid] = {
            "platform": "Zepto",
            "platform_badge": "🟣 Zepto",
            "item_id": iid,
            "title": slug_title,
            "price": 0.0,
            "currency": "₹",
            "url": clean_url,
            "image_url": None,
            "pincode": pin,
            "in_stock": False,
            "offers": [],
        }
    return results


def _fetch_zepto_via_apify(url: str, item_id: str, pincode: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Fetch Zepto product pricing and stock via memo23~zepto-product-scraper Apify actor."""
    pin = re.sub(r"\D", "", str(pincode or "110001"))[:6] or "110001"
    clean_url = url.split("?")[0]
    rows = _run_apify_actor_sync(
        "memo23~zepto-product-scraper",
        {
            "startUrls": [{"url": clean_url}],
            "pincode": pin,
            "maxItems": 5,
            "compact": False,
        },
        timeout_sec=65,
    )
    if rows is None:
        return None

    def _find_exact(dataset: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        target_id = str(item_id).lower()
        for r in dataset:
            if str(r.get("variantId") or "").lower() == target_id or str(r.get("productId") or "").lower() == target_id:
                return r
        return None

    matched = _find_exact(rows) or (rows[0] if rows else None)

    m_slug = re.search(r"/pn/([^/]+)/", clean_url, re.I)
    slug_query = m_slug.group(1).replace("-", " ").strip() if m_slug else ""

    if not matched and slug_query:
        s_rows = _run_apify_actor_sync(
            "memo23~zepto-product-scraper",
            {
                "searchQueries": [slug_query],
                "pincode": pin,
                "maxItems": 5,
                "compact": False,
            },
            timeout_sec=65,
        )
        if s_rows:
            matched = _find_exact(s_rows)

    if matched:
        built = _build_zepto_product_from_row(matched, item_id, clean_url, pin)
        if built:
            return built

    # Actor succeeded cleanly with no active stock at this PIN's dark store -> return clean Out-of-Stock object
    if slug_query:
        return {
            "platform": "Zepto",
            "platform_badge": "🟣 Zepto",
            "item_id": item_id,
            "title": slug_query.title(),
            "price": 0.0,
            "currency": "₹",
            "url": clean_url,
            "image_url": None,
            "pincode": pin,
            "in_stock": False,
            "offers": [],
        }
    return None


def extract_zepto_id(url: str) -> str:
    """Extract product variant ID (pvid) from Zepto URL."""
    m = re.search(r"/(?:pvid|prid)/([A-Za-z0-9-]+)", url)
    if m:
        return m.group(1)
    import hashlib
    return "ZEP_" + hashlib.md5(url.encode("utf-8")).hexdigest()[:10].upper()


def parse_zepto_html(raw_html: str, item_id: str, url: str, pincode: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Parse Zepto HTML / Next.js JSON / LD+JSON into product dict; reject AWS WAF shells."""
    if not raw_html or len(raw_html) < 50:
        return None
    low = raw_html.lower()
    if "awswaf" in low or ("challenge" in low and "schema.org" not in low and "__next_data__" not in low):
        return None

    soup = BeautifulSoup(raw_html, "html.parser")
    ld = _extract_ld_product_fields(soup)
    title = ld.get("title")
    price = ld.get("price")
    img_url = ld.get("image_url")
    in_stock = ld.get("in_stock", True)

    if not title:
        og_t = soup.find("meta", property="og:title")
        if og_t and og_t.get("content"):
            title = re.sub(r"\s*\|\s*Zepto.*$", "", _html.unescape(og_t["content"].strip()), flags=re.I).strip()

    if not img_url:
        og_i = soup.find("meta", property="og:image")
        if og_i and og_i.get("content"):
            img_url = og_i["content"].strip()

    if price is None:
        m_sp = re.search(r'"(?:discountedSellingPrice|sellingPrice)"\s*:\s*(\d+(?:\.\d+)?)', raw_html)
        m_mrp = re.search(r'"mrp"\s*:\s*(\d+(?:\.\d+)?)', raw_html)
        if m_sp:
            try:
                sp_val = float(m_sp.group(1))
                mrp_val = float(m_mrp.group(1)) if m_mrp else 0.0
                # Zepto API/Next payloads express prices in paise when mrp is present >= 1000
                if mrp_val >= 1000 and sp_val >= 100:
                    sp_val = round(sp_val / 100.0, 2)
                if sp_val > 0:
                    price = sp_val
            except ValueError:
                pass

    if (
        re.search(r'"(?:outOfStock|isOutOfStock)"\s*:\s*true', raw_html, re.I)
        or re.search(r'"availableQuantity"\s*:\s*0\b', raw_html)
    ):
        in_stock = False

    if not title or (in_stock and (not price or price <= 0)):
        return None

    return {
        "platform": "Zepto",
        "platform_badge": "🟣 Zepto",
        "item_id": item_id,
        "title": title,
        "price": round(float(price or 0.0), 2),
        "currency": "₹",
        "url": url,
        "image_url": img_url,
        "pincode": str(pincode or "110001"),
        "in_stock": in_stock,
        "offers": [],
    }


def fetch_zepto_product(url: str, pincode: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Fetch live Zepto product details for the specified delivery pincode."""
    clean_target = clean_url_from_text(url)
    item_id = extract_zepto_id(clean_target)
    if _get_apify_token():
        apify_res = _fetch_zepto_via_apify(clean_target, item_id, pincode=pincode)
        if apify_res:
            return apify_res
    return _fetch_qcom_with_fallback([clean_target], HEADERS, None, parse_zepto_html, item_id, clean_target, pincode=pincode)


# =====================================================================
# Unified Fetcher
# =====================================================================

def fetch_product(url_or_text: str, pincode: Optional[str] = None, include_sellers: bool = False) -> Optional[Dict[str, Any]]:
    """Automatically detect platform and fetch live product details for specified pincode."""
    t0 = time.monotonic()
    clean_target = clean_url_from_text(url_or_text)
    platform = detect_platform(clean_target)

    dispatch = {
        "RelianceDigital": fetch_reliancedigital_product,
        "Croma": fetch_croma_product,
        "JioMart": fetch_jiomart_product,
        "Samsung": fetch_samsung_product,
        "Flipkart": fetch_flipkart_product,
        "Amazon": fetch_amazon_product,
        "Myntra": fetch_myntra_product,
        "Nykaa": fetch_nykaa_product,
        "Tira": fetch_tira_product,
        "Meesho": fetch_meesho_product,
        "Savana": fetch_savana_product,
        "Swiggy": fetch_swiggy_product,
        "Blinkit": fetch_blinkit_product,
        "Zepto": fetch_zepto_product,
    }

    res: Optional[Dict[str, Any]] = None
    scrape_err = ""
    try:
        if platform in dispatch:
            res = dispatch[platform](clean_target, pincode=pincode)
        else:
            # Fallback cascade across supported platforms
            for fetcher in [
                fetch_amazon_product,
                fetch_flipkart_product,
                fetch_myntra_product,
                fetch_nykaa_product,
                fetch_tira_product,
                fetch_savana_product,
                fetch_meesho_product,
                fetch_jiomart_product,
                fetch_reliancedigital_product,
                fetch_croma_product,
                fetch_samsung_product,
                fetch_swiggy_product,
                fetch_blinkit_product,
                fetch_zepto_product,
            ]:
                res = fetcher(clean_target, pincode=pincode)
                if res:
                    break
    except Exception as exc:
        scrape_err = str(exc)

    duration_ms = int((time.monotonic() - t0) * 1000)
    resolved_platform = (res.get("platform") if isinstance(res, dict) else None) or platform or "Unknown"
    has_valid_result = bool(
        res
        and (
            (res.get("price") or 0) > 0
            or (res.get("title") and not res.get("in_stock", True))
        )
    )
    if not has_valid_result and not scrape_err:
        scrape_err = "Empty product or CAPTCHA/blocked response"

    try:
        import database
        database.log_scrape_event(
            platform=resolved_platform,
            url=clean_target,
            success=has_valid_result,
            duration_ms=duration_ms,
            error_message="" if has_valid_result else scrape_err,
        )
    except Exception:
        pass

    if res is not None:
        res.setdefault("offers", [])
        res.setdefault("seller", None)
        res.setdefault("other_sellers_url", None)
        res.setdefault("sellers", [])
        if include_sellers:
            res["sellers"] = _enrich_sellers_for_product(res, pincode=pincode)
    return res


def _parse_amazon_aod_sellers(aod_html: str, currency: str = "₹") -> List[Dict[str, str]]:
    """Parse all seller entries from Amazon's aodAjaxMain HTML fragment."""
    sellers: List[Dict[str, str]] = []
    seen = set()
    soup = BeautifulSoup(aod_html, "html.parser")
    nodes = []
    pinned = soup.select_one("#aod-pinned-offer")
    if pinned:
        nodes.append(pinned)
    nodes.extend(soup.select("#aod-offer"))

    for node in nodes:
        # Seller name
        s_el = node.select_one("#aod-offer-soldBy a[aria-label]") or node.select_one("#aod-offer-soldBy a")
        s_name = " ".join(s_el.get_text(" ", strip=True).split()) if s_el else ""
        if not s_name:
            sb_block = node.select_one("#aod-offer-soldBy")
            if sb_block:
                sb_txt = " ".join(sb_block.get_text(" ", strip=True).split())
                m_s = re.search(r"Sold by\s+(.+?)(?:\s+Fulfilled|\s+\d|\s*$)", sb_txt, re.I)
                if m_s:
                    s_name = m_s.group(1).strip()

        # Price
        p_el = node.select_one(".a-price .a-offscreen")
        p_txt = p_el.get_text(strip=True) if p_el else ""
        if not p_txt:
            whole = node.select_one(".a-price-whole")
            if whole:
                w = whole.get_text(strip=True).rstrip(".")
                p_txt = f"{currency}{w}"

        # Condition (New / Renewed / Used)
        c_el = node.select_one("#aod-offer-heading")
        cond = " ".join(c_el.get_text(" ", strip=True).split()) if c_el else "New"

        if not s_name and not p_txt:
            continue
        key = (s_name.lower(), p_txt, cond.lower())
        if key in seen:
            continue
        seen.add(key)
        sellers.append({
            "name": s_name or "Amazon Seller",
            "price": p_txt,
            "condition": cond,
        })
    return sellers


def _parse_flipkart_sellers_api(api_json: Dict[str, Any], currency: str = "₹") -> List[Dict[str, str]]:
    """Parse all sellers and their live prices from Flipkart's dynamic product-sellers API JSON."""
    sellers: List[Dict[str, str]] = []
    seen = set()
    items = (
        api_json.get("RESPONSE", {})
        .get("data", {})
        .get("product_seller_detail_1", {})
        .get("data", [])
    )
    if not isinstance(items, list):
        return sellers

    for it in items:
        if not isinstance(it, dict):
            continue
        val = it.get("value") or {}
        s_info = (val.get("sellerInfo") or {}).get("value") or {}
        s_name = str(s_info.get("name") or "").strip()
        if not s_name:
            continue

        pricing_val = (val.get("pricing") or {}).get("value") or {}
        fp = pricing_val.get("finalPrice") or {}
        dec = fp.get("decimalValue")
        if dec is None:
            prices = pricing_val.get("prices") or []
            if prices and isinstance(prices[0], dict):
                dec = prices[0].get("decimalValue")

        price_str = ""
        price_num = float("inf")
        if dec is not None:
            try:
                price_num = float(dec)
                price_str = f"{currency}{price_num:,.2f}"
            except (TypeError, ValueError):
                pass

        rating_val = (s_info.get("rating") or {}).get("average")
        cond_parts = []
        if val.get("selected"):
            cond_parts.append("Selected")
        if rating_val:
            cond_parts.append(f"★ {rating_val}")
        cond = " • ".join(cond_parts)

        key = (s_name.lower(), price_str)
        if key in seen:
            continue
        seen.add(key)
        sellers.append({
            "name": s_name,
            "price": price_str,
            "condition": cond,
            "_sort_price": price_num,
        })

    sellers.sort(key=lambda x: x.get("_sort_price", float("inf")))
    for s in sellers:
        s.pop("_sort_price", None)
    return sellers


def _norm_price_val(p_str: str) -> Optional[float]:
    """Parse numeric price value from formatted currency string for deduplication/sorting."""
    m_num = re.search(r"([\d,]+(?:\.\d+)?)", str(p_str or ""))
    if not m_num:
        return None
    try:
        return round(float(m_num.group(1).replace(",", "")), 2)
    except ValueError:
        return None


def _enrich_sellers_for_product(prod: Dict[str, Any], pincode: Optional[str] = None) -> List[Dict[str, str]]:
    """Fetch full multi-seller list and pricing for an already-fetched product dict."""
    platform = prod.get("platform", "Unknown")
    sellers: List[Dict[str, str]] = []
    primary_seller = prod.get("seller")
    other_url = prod.get("other_sellers_url")
    currency = prod.get("currency", "₹")

    if primary_seller:
        sellers.append({
            "name": primary_seller,
            "price": f"{currency}{prod['price']:,.2f}" if prod.get("price") else "",
            "condition": "Buy Box",
        })

    # Amazon: Fetch server-rendered AOD multi-seller fragment
    if platform == "Amazon" and prod.get("item_id"):
        asin = prod["item_id"]
        domain = "amazon.com" if "amazon.com" in prod["url"].lower() else "amazon.in"
        aod_url = f"https://www.{domain}/gp/product/ajax/aodAjaxMain?asin={asin}&pc=dp"
        try:
            r = requests.get(aod_url, impersonate="chrome124", headers=AMAZON_HEADERS, timeout=15)
            if r.status_code == 200 and len(r.text) > 500:
                aod_sellers = _parse_amazon_aod_sellers(r.text, currency=currency)
                for s in aod_sellers:
                    s_val = _norm_price_val(s["price"])
                    is_dup = any(
                        existing["name"].lower() == s["name"].lower()
                        and (existing["price"] == s["price"] or (s_val is not None and _norm_price_val(existing["price"]) == s_val))
                        for existing in sellers
                    )
                    if not is_dup:
                        sellers.append(s)
        except Exception as e:
            logger.debug(f"Amazon AOD seller fetch failed for {asin}: {e}")

    # Flipkart: Query Flipkart's dynamic product-sellers API for all sellers & prices
    elif platform == "Flipkart" and prod.get("item_id") and prod["item_id"] != "FLIPKART_ITEM":
        pid = prod["item_id"]
        pin = str(pincode or "110001").strip()
        fk_api_headers = {
            "User-Agent": HEADERS["User-Agent"],
            "Accept": "*/*",
            "Content-Type": "application/json",
            "X-User-Agent": f"{HEADERS['User-Agent']} FKUA/website/42/website/Desktop",
            "Origin": "https://www.flipkart.com",
            "Referer": other_url or prod["url"],
        }
        try:
            r_fk = requests.post(
                "https://2.rome.api.flipkart.com/api/3/page/dynamic/product-sellers",
                json={"requestContext": {"productId": pid}, "locationContext": {"pincode": pin}},
                headers=fk_api_headers,
                impersonate="chrome120",
                timeout=15,
            )
            if r_fk.status_code == 200:
                fk_sellers = _parse_flipkart_sellers_api(r_fk.json(), currency=currency)
                if fk_sellers:
                    for s in fk_sellers:
                        s_val = _norm_price_val(s["price"])
                        existing_idx = next(
                            (
                                idx
                                for idx, ex in enumerate(sellers)
                                if ex["name"].lower() == s["name"].lower()
                                and (ex["price"] == s["price"] or (s_val is not None and _norm_price_val(ex["price"]) == s_val))
                            ),
                            None,
                        )
                        if existing_idx is None:
                            sellers.append(s)
                        elif s.get("condition") and "Buy Box" in sellers[existing_idx].get("condition", ""):
                            sellers[existing_idx]["condition"] = f"Buy Box • {s['condition']}"
                    sellers.sort(key=lambda x: _norm_price_val(x["price"]) if _norm_price_val(x["price"]) is not None else float("inf"))
        except Exception as e:
            logger.debug(f"Flipkart product-sellers API failed for {pid}: {e}")

    return sellers


def fetch_sellers(url_or_text: str, pincode: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """
    On-demand seller fetcher (never called during background price polling).
    Returns product summary, primary Buy Box seller, full seller list (where available),
    and direct 'See all sellers' URL.
    """
    prod = fetch_product(url_or_text, pincode=pincode, include_sellers=True)
    if not prod:
        return None

    other_url = prod.get("other_sellers_url")
    return {
        "product": prod,
        "primary_seller": prod.get("seller"),
        "sellers": prod.get("sellers") or [],
        "all_sellers_url": other_url or prod["url"],
        "has_other_sellers_link": bool(other_url),
    }


_webshare_slot_cache: Dict[str, Dict[str, Any]] = {}


def _fetch_single_webshare_stats(slot: str, api_key: str, label: str, force_refresh: bool = False) -> Dict[str, Any]:
    """Fetch live Webshare API v2 bandwidth and request stats for a single account slot (cached 60s)."""
    now = time.time()
    cached = _webshare_slot_cache.get(slot)
    if not force_refresh and cached and cached.get("key") == api_key and (now - float(cached.get("ts") or 0)) < 60:
        return dict(cached["data"])

    hdrs = {"Authorization": f"Token {api_key.strip()}"}
    result: Dict[str, Any] = {"configured": True, "ok": False, "slot": slot, "label": label}
    try:
        r_agg = requests.get("https://proxy.webshare.io/api/v2/stats/aggregate/", headers=hdrs, timeout=10)
        if r_agg.status_code != 200:
            result["error"] = f"Webshare ({label}) aggregate API HTTP {r_agg.status_code}"
            return result
        agg = r_agg.json() or {}

        sub_info: Dict[str, Any] = {}
        try:
            r_sub = requests.get("https://proxy.webshare.io/api/v2/subscription/", headers=hdrs, timeout=10)
            if r_sub.status_code == 200:
                sub_info = r_sub.json() or {}
        except Exception:
            pass

        bw_bytes = float(agg.get("bandwidth_total") or 0)
        bw_mb = round(bw_bytes / (1024 * 1024), 2)
        bw_gb = round(bw_bytes / (1024 * 1024 * 1024), 4)

        limit_bytes = float(sub_info.get("bandwidth_limit") or 0)
        limit_gb = round(limit_bytes / (1024 * 1024 * 1024), 2) if limit_bytes > 0 else 1.0

        req_total = int(agg.get("requests_total") or 0)
        req_ok = int(agg.get("requests_successful") or 0)
        req_fail = int(agg.get("requests_failed") or 0)
        success_rate = round((req_ok / req_total) * 100.0, 1) if req_total > 0 else 100.0

        result = {
            "configured": True,
            "ok": True,
            "slot": slot,
            "label": label,
            "bandwidth_bytes": int(bw_bytes),
            "bandwidth_mb": bw_mb,
            "bandwidth_gb": bw_gb,
            "bandwidth_limit_gb": limit_gb,
            "bandwidth_remaining_gb": round(max(0.0, limit_gb - bw_gb), 4),
            "requests_total": req_total,
            "requests_successful": req_ok,
            "requests_failed": req_fail,
            "success_rate": success_rate,
            "proxies_used": int(agg.get("number_of_proxies_used") or 0),
            "countries_used": agg.get("countries_used") or {},
            "plan_name": (sub_info.get("plan") or {}).get("name") if isinstance(sub_info.get("plan"), dict) else "Free / Standard",
        }
        _webshare_slot_cache[slot] = {"ts": now, "key": api_key, "data": result}
    except Exception as exc:
        result["error"] = f"{label}: {exc}"
    return dict(result)


def get_webshare_usage_stats(force_refresh: bool = False) -> Dict[str, Any]:
    """Fetch live Webshare stats across both rotating accounts (webshare_io_new <-> webshare_io)."""
    accounts = _get_webshare_accounts()
    if not accounts:
        return {"configured": False, "error": "webshare_io / webshare_io_new API key not configured"}

    rot = _get_webshare_rotation_state()
    by_slot = {acc["slot"]: acc for acc in accounts}
    ordered_accounts = [by_slot[s] for s in rot["order"] if s in by_slot]

    slot_stats: List[Dict[str, Any]] = []
    for acc in ordered_accounts:
        slot_stats.append(_fetch_single_webshare_stats(acc["slot"], acc["key"], acc["label"], force_refresh=force_refresh))

    now = time.time()
    active_stat: Optional[Dict[str, Any]] = None
    for st in slot_stats:
        if (
            st.get("ok")
            and float(st.get("bandwidth_remaining_gb") or 0.0) > 0.001
            and now >= _PROXY_EXHAUSTED_BY_SLOT.get(st["slot"], 0.0)
        ):
            active_stat = st
            break
    if active_stat is None:
        for st in slot_stats:
            if st.get("ok") and float(st.get("bandwidth_remaining_gb") or 0.0) > 0.001:
                active_stat = st
                break
    if active_stat is None:
        active_stat = slot_stats[0]

    combined_limit_gb = round(sum(float(s.get("bandwidth_limit_gb") or 0.0) for s in slot_stats if s.get("ok")), 2)
    combined_remaining_gb = round(sum(float(s.get("bandwidth_remaining_gb") or 0.0) for s in slot_stats if s.get("ok")), 4)
    combined_used_mb = round(sum(float(s.get("bandwidth_mb") or 0.0) for s in slot_stats if s.get("ok")), 2)

    summaries: List[Dict[str, Any]] = []
    for st in slot_stats:
        summaries.append({
            "slot": st.get("slot"),
            "label": st.get("label"),
            "is_active": st.get("slot") == active_stat.get("slot"),
            "is_scheduled": st.get("slot") == rot["scheduled_slot"],
            "ok": bool(st.get("ok")),
            "bandwidth_mb": st.get("bandwidth_mb", 0.0),
            "bandwidth_limit_gb": st.get("bandwidth_limit_gb", 1.0),
            "bandwidth_remaining_gb": st.get("bandwidth_remaining_gb", 0.0),
            "success_rate": st.get("success_rate", 0.0),
            "requests_total": st.get("requests_total", 0),
            "error": st.get("error"),
        })

    out = dict(active_stat)
    out.update({
        "active_slot": active_stat.get("slot"),
        "active_label": active_stat.get("label"),
        "scheduled_slot": rot["scheduled_slot"],
        "rotation_days": rot["rotation_days"],
        "start_date": rot["start_date"],
        "next_switch_date": rot["next_switch_date"],
        "days_until_switch": rot["days_until_switch"],
        "combined_limit_gb": combined_limit_gb,
        "combined_remaining_gb": combined_remaining_gb,
        "combined_used_mb": combined_used_mb,
        "accounts": summaries,
    })
    return out
