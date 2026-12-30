"""Admin Web Dashboard for StockMighty Bot (@Stockmightybot).

Runs alongside bot.py inside the same Railway container (sharing SQLite WAL alerts.db)
or standalone via `python admin_web.py`.

Features:
- Dual-role authentication: Full Admin (ADMIN_USERNAME / ADMIN_PASSWORD) and
  Read-Only Client View (CLIENT_USERNAME / CLIENT_PASSWORD, e.g. Daisha Electronic)
- Force Check Now (single product & background check-all)
- Add Product directly for any user_id + target price + PIN codes
- Inline Target Price & PIN editing
- Interactive Price History Line Charts (Chart.js)
- Seller Comparison (Buy Box & competitors) & Bank/Coupon Offers Viewer
- Complete Alert History Log & Broadcast / Direct Telegram messaging
- Webshare Proxy Usage Widget & Per-Platform Scraper Health / Error Logs
- Runtime Settings Panel (CHECK_INTERVAL, pause/resume polling, free plan quota)
- User Names, Tags & SaaS Quota Plans (free vs vip)
"""

from __future__ import annotations

import os
import io
import csv
import hmac
import hashlib
import logging
import threading
import time
from datetime import datetime, timezone
from functools import wraps
from dotenv import load_dotenv
from flask import (
    Flask,
    request,
    session,
    redirect,
    url_for,
    jsonify,
    Response,
    render_template_string,
)

import database
import product_service

load_dotenv()
logger = logging.getLogger("AdminWeb")

ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin").strip()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "stockmighty123").strip()
CLIENT_USERNAME = os.getenv("CLIENT_USERNAME", "daisha").strip()
CLIENT_PASSWORD = os.getenv("CLIENT_PASSWORD", "daisha2026").strip()
USING_DEFAULT_PASSWORD = (os.getenv("ADMIN_PASSWORD") is None)
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", 900))

app = Flask(__name__)
_secret_seed = os.getenv("ADMIN_SECRET_KEY") or f"{ADMIN_USERNAME}:{ADMIN_PASSWORD}:{CLIENT_USERNAME}:{os.getenv('TELEGRAM_BOT_TOKEN', 'dev')}"
app.secret_key = hashlib.sha256(_secret_seed.encode("utf-8")).hexdigest()

_check_all_lock = threading.Lock()
_check_all_state = {
    "running": False,
    "total": 0,
    "done": 0,
    "updated": 0,
    "failed": 0,
    "last_run": None,
}


def login_required(fn):
    @wraps(fn)
    def _wrapped(*args, **kwargs):
        if not session.get("admin_logged_in"):
            if request.path.startswith("/api/"):
                return jsonify({"error": "Unauthorized"}), 401
            return redirect(url_for("login_page"))
        return fn(*args, **kwargs)
    return _wrapped


def admin_only(fn):
    @wraps(fn)
    def _wrapped(*args, **kwargs):
        if session.get("role") != "admin":
            return jsonify({"error": "Forbidden: Read-only client account cannot modify data"}), 403
        return fn(*args, **kwargs)
    return _wrapped


def _scrape_and_update_product(prod: dict) -> dict:
    """Run live scrape for a tracked_products row and persist price, stock, offers, sellers, and history."""
    product_id = prod["id"]
    pins = prod.get("pincodes") or database.parse_pincodes(prod.get("pincode")) or [database.DEFAULT_PINCODE]
    url = prod["url"]

    pin_status = {}
    best_live = None
    best_price = None

    for idx, pin in enumerate(pins):
        # Fetch full sellers only on the first PIN for speed
        live = product_service.fetch_product(url, pincode=pin, include_sellers=(idx == 0))
        if not live:
            continue
        in_stock = bool(live.get("in_stock", True))
        pin_status[pin] = in_stock
        p_val = float(live.get("price") or 0.0)
        if best_live is None:
            best_live = live
        if in_stock and p_val > 0 and (best_price is None or p_val < best_price):
            best_price = p_val
            best_live = live

    if not best_live:
        return {"ok": False, "error": "Could not scrape live data (CAPTCHA/timeout or invalid link)"}

    final_stock = any(pin_status.values()) if pin_status else bool(best_live.get("in_stock", True))
    final_price = best_price if best_price is not None else float(best_live.get("price") or 0.0)

    if len(pins) > 1 and pin_status:
        database.update_product_pincode_status(product_id, pin_status)
    elif pin_status:
        database.update_product_pincode_status(product_id, pin_status)

    database.update_product_stock_status(
        product_id,
        is_in_stock=final_stock,
        current_price=final_price if (final_stock and final_price > 0) else None,
    )
    if final_stock and final_price > 0:
        database.update_product_price(product_id, final_price)
        database.record_price_history(product_id, final_price, is_in_stock=True)

    if best_live.get("offers") is not None:
        database.update_product_offers(product_id, best_live.get("offers") or [])
    if best_live.get("sellers"):
        database.update_product_sellers(product_id, best_live.get("sellers") or [])

    return {
        "ok": True,
        "product": database.get_product_by_id_admin(product_id),
        "live": {
            "price": final_price,
            "in_stock": final_stock,
            "pin_status": pin_status,
            "offers_count": len(best_live.get("offers") or []),
            "sellers_count": len(best_live.get("sellers") or []),
        },
    }


def _run_check_all_worker(products_list: list) -> None:
    try:
        for prod in products_list:
            res = _scrape_and_update_product(prod)
            with _check_all_lock:
                _check_all_state["done"] += 1
                if res.get("ok"):
                    _check_all_state["updated"] += 1
                else:
                    _check_all_state["failed"] += 1
            time.sleep(0.8)
    finally:
        with _check_all_lock:
            _check_all_state["running"] = False
            _check_all_state["last_run"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


LOGIN_HTML = """<!DOCTYPE html>
<html lang="en" class="dark">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>StockMighty Admin — Login</title>
  <script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="bg-slate-950 text-slate-100 min-h-screen flex items-center justify-center p-4">
  <div class="w-full max-w-md bg-slate-900 border border-slate-800 rounded-2xl p-8 shadow-2xl">
    <div class="flex items-center gap-3 mb-6">
      <div class="w-11 h-11 rounded-xl bg-gradient-to-br from-blue-500 to-cyan-400 flex items-center justify-center font-bold text-lg text-slate-950">S</div>
      <div>
        <h1 class="text-xl font-bold text-white">StockMighty SaaS Console</h1>
        <p class="text-xs text-slate-400">@Stockmightybot • Admin & Client Portal</p>
      </div>
    </div>
    {% if error %}
      <div class="mb-4 p-3 rounded-lg bg-rose-950/60 border border-rose-700 text-rose-200 text-sm">{{ error }}</div>
    {% endif %}
    <form method="POST" class="space-y-4">
      <div>
        <label class="block text-xs font-medium text-slate-400 mb-1">Username</label>
        <input name="username" required autofocus class="w-full px-3.5 py-2.5 rounded-lg bg-slate-950 border border-slate-700 text-white focus:outline-none focus:border-blue-500" placeholder="admin or daisha" />
      </div>
      <div>
        <label class="block text-xs font-medium text-slate-400 mb-1">Password</label>
        <input type="password" name="password" required class="w-full px-3.5 py-2.5 rounded-lg bg-slate-950 border border-slate-700 text-white focus:outline-none focus:border-blue-500" placeholder="••••••••" />
      </div>
      <button type="submit" class="w-full py-2.5 rounded-lg bg-blue-600 hover:bg-blue-500 font-semibold text-white transition">Sign In</button>
    </form>
  </div>
</body>
</html>"""


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en" class="dark">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>StockMighty Command Center</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
</head>
<body class="bg-slate-950 text-slate-100 min-h-screen">
  <!-- Top Navbar -->
  <header class="border-b border-slate-800 bg-slate-900/90 backdrop-blur sticky top-0 z-20">
    <div class="max-w-7xl mx-auto px-4 sm:px-6 py-3 flex flex-wrap items-center justify-between gap-3">
      <div class="flex items-center gap-3">
        <div class="w-9 h-9 rounded-xl bg-gradient-to-br from-blue-500 to-cyan-400 flex items-center justify-center font-bold text-slate-950">S</div>
        <div>
          <div class="flex items-center gap-2">
            <h1 class="text-lg font-bold text-white leading-tight">StockMighty Command Center</h1>
            {% if is_admin %}
              <span class="px-2 py-0.5 rounded-full text-[10px] font-bold bg-blue-600/20 text-blue-300 border border-blue-500/40">FULL ADMIN</span>
            {% else %}
              <span class="px-2 py-0.5 rounded-full text-[10px] font-bold bg-amber-500/20 text-amber-300 border border-amber-500/40">READ-ONLY CLIENT • DAISHA ELECTRONIC</span>
            {% endif %}
          </div>
          <p class="text-xs text-slate-400">@Stockmightybot • <span id="nav-polling-status">Polling every {{ interval_min }}m</span></p>
        </div>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        {% if is_admin %}
        <button onclick="openAddModal()" class="px-3 py-1.5 rounded-lg bg-blue-600 hover:bg-blue-500 text-xs font-semibold text-white transition">+ Add Product</button>
        {% endif %}
        <button onclick="refreshAll()" class="px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 border border-slate-700 text-xs font-medium text-slate-200 transition">Refresh</button>
        <a href="/api/export/csv" class="px-3 py-1.5 rounded-lg bg-emerald-600/20 hover:bg-emerald-600/30 border border-emerald-500/40 text-xs font-medium text-emerald-300 transition">Export CSV</a>
        <a href="/logout" class="px-3 py-1.5 rounded-lg bg-rose-600/20 hover:bg-rose-600/30 border border-rose-500/40 text-xs font-medium text-rose-300 transition">Logout</a>
      </div>
    </div>
  </header>

  <main class="max-w-7xl mx-auto px-4 sm:px-6 py-6 space-y-6">
    {% if using_default_pw and is_admin %}
    <div class="p-3 rounded-xl bg-amber-950/40 border border-amber-600/40 text-amber-200 text-xs">
      <strong>Security Notice:</strong> Set <code class="bg-slate-900 px-1.5 py-0.5 rounded">ADMIN_PASSWORD</code> and <code class="bg-slate-900 px-1.5 py-0.5 rounded">CLIENT_PASSWORD</code> in Railway Variables for production.
    </div>
    {% endif %}

    <!-- KPI Cards -->
    <section class="grid grid-cols-2 md:grid-cols-6 gap-3.5">
      <div class="bg-slate-900 border border-slate-800 rounded-2xl p-4">
        <p class="text-xs text-slate-400">Total Users</p>
        <p id="stat-users" class="text-2xl font-bold text-white mt-1">—</p>
      </div>
      <div class="bg-slate-900 border border-slate-800 rounded-2xl p-4">
        <p class="text-xs text-slate-400">Active Tracked</p>
        <p id="stat-active" class="text-2xl font-bold text-blue-400 mt-1">—</p>
      </div>
      <div class="bg-slate-900 border border-slate-800 rounded-2xl p-4">
        <p class="text-xs text-slate-400">In Stock / OOS</p>
        <p id="stat-stock" class="text-2xl font-bold text-emerald-400 mt-1">—</p>
      </div>
      <div class="bg-slate-900 border border-slate-800 rounded-2xl p-4">
        <p class="text-xs text-slate-400">Deals Triggered</p>
        <p id="stat-triggered" class="text-2xl font-bold text-purple-400 mt-1">—</p>
      </div>
      <div class="bg-slate-900 border border-slate-800 rounded-2xl p-4">
        <p class="text-xs text-slate-400">Potential Savings</p>
        <p id="stat-savings" class="text-2xl font-bold text-cyan-400 mt-1">—</p>
      </div>
      <div class="bg-slate-900 border border-slate-800 rounded-2xl p-4">
        <p class="text-xs text-slate-400">Alerts Logged</p>
        <p id="stat-alerts-count" class="text-2xl font-bold text-amber-400 mt-1">—</p>
      </div>
    </section>

    <!-- Charts Row -->
    <section class="grid grid-cols-1 lg:grid-cols-2 gap-5">
      <div class="bg-slate-900 border border-slate-800 rounded-2xl p-5">
        <h2 class="text-sm font-semibold text-slate-200 mb-3">Products by Platform</h2>
        <div class="h-52"><canvas id="platformChart"></canvas></div>
      </div>
      <div class="bg-slate-900 border border-slate-800 rounded-2xl p-5">
        <h2 class="text-sm font-semibold text-slate-200 mb-3">Top Tracked Delivery PIN Codes</h2>
        <div class="h-52"><canvas id="pinChart"></canvas></div>
      </div>
    </section>

    <!-- Navigation Tabs -->
    <div class="flex flex-wrap items-center gap-2 border-b border-slate-800 pb-2.5">
      <button id="tab-products" onclick="switchTab('products')" class="px-4 py-2 rounded-lg text-sm font-semibold bg-blue-600 text-white">Tracked Products</button>
      <button id="tab-users" onclick="switchTab('users')" class="px-4 py-2 rounded-lg text-sm font-semibold bg-slate-900 text-slate-400 hover:text-white">Users & Plans</button>
      <button id="tab-alerts" onclick="switchTab('alerts')" class="px-4 py-2 rounded-lg text-sm font-semibold bg-slate-900 text-slate-400 hover:text-white">Alert History Log</button>
      <button id="tab-health" onclick="switchTab('health')" class="px-4 py-2 rounded-lg text-sm font-semibold bg-slate-900 text-slate-400 hover:text-white">System & Proxy Health</button>
      {% if is_admin %}
      <button id="tab-ops" onclick="switchTab('ops')" class="px-4 py-2 rounded-lg text-sm font-semibold bg-slate-900 text-slate-400 hover:text-white">Broadcast & Settings</button>
      {% endif %}
    </div>

    <!-- TAB 1: PRODUCTS -->
    <section id="panel-products" class="space-y-4">
      <div class="flex flex-wrap items-center gap-3 bg-slate-900 border border-slate-800 rounded-xl p-3.5">
        <input id="filter-search" oninput="loadProducts()" placeholder="Search title, ASIN, PIN, username, or User ID..." class="flex-1 min-w-[200px] px-3 py-2 rounded-lg bg-slate-950 border border-slate-700 text-sm text-white focus:outline-none focus:border-blue-500" />
        <select id="filter-status" onchange="loadProducts()" class="px-3 py-2 rounded-lg bg-slate-950 border border-slate-700 text-sm text-white">
          <option value="active">Active Only</option>
          <option value="all">All Statuses</option>
          <option value="triggered">Triggered</option>
          <option value="inactive">Stopped / Inactive</option>
        </select>
        <select id="filter-platform" onchange="loadProducts()" class="px-3 py-2 rounded-lg bg-slate-950 border border-slate-700 text-sm text-white">
          <option value="all">All Platforms</option>
          <option value="Amazon">Amazon</option>
          <option value="Flipkart">Flipkart</option>
          <option value="JioMart">JioMart</option>
          <option value="RelianceDigital">Reliance Digital</option>
          <option value="Croma">Croma</option>
          <option value="Samsung">Samsung</option>
          <option value="Myntra">Myntra</option>
          <option value="Nykaa">Nykaa</option>
          <option value="Tira">Tira</option>
          <option value="Savana">Savana</option>
          <option value="Meesho">Meesho</option>
          <option value="Swiggy">Swiggy Instamart</option>
          <option value="Blinkit">Blinkit</option>
          <option value="Zepto">Zepto</option>
        </select>
        {% if is_admin %}
        <button id="btn-check-all" onclick="forceCheckAll()" class="px-3.5 py-2 rounded-lg bg-indigo-600/30 hover:bg-indigo-600/50 border border-indigo-500/40 text-xs font-semibold text-indigo-200 transition">⚡ Force Check All</button>
        {% endif %}
        <span id="user-filter-chip" class="hidden px-2.5 py-1 rounded-lg bg-blue-600/20 border border-blue-500/40 text-xs text-blue-300 flex items-center gap-2">
          <span id="user-filter-label"></span>
          <button onclick="clearUserFilter()" class="text-white font-bold">×</button>
        </span>
      </div>
      <div id="check-all-banner" class="hidden p-3 rounded-xl bg-indigo-950/60 border border-indigo-500/40 text-xs text-indigo-200"></div>

      <div class="bg-slate-900 border border-slate-800 rounded-2xl overflow-hidden">
        <div class="overflow-x-auto">
          <table class="w-full text-left text-sm">
            <thead class="bg-slate-950/70 text-slate-400 text-xs uppercase border-b border-slate-800">
              <tr>
                <th class="px-4 py-3">Product</th>
                <th class="px-4 py-3">Platform</th>
                <th class="px-4 py-3">User</th>
                <th class="px-4 py-3">Live / Lowest</th>
                <th class="px-4 py-3">Target Price</th>
                <th class="px-4 py-3">PINs & Stock</th>
                <th class="px-4 py-3">Sellers & Offers</th>
                <th class="px-4 py-3 text-right">Actions</th>
              </tr>
            </thead>
            <tbody id="products-tbody" class="divide-y divide-slate-800/70"></tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- TAB 2: USERS & PLANS -->
    <section id="panel-users" class="hidden bg-slate-900 border border-slate-800 rounded-2xl overflow-hidden">
      <div class="overflow-x-auto">
        <table class="w-full text-left text-sm">
          <thead class="bg-slate-950/70 text-slate-400 text-xs uppercase border-b border-slate-800">
            <tr>
              <th class="px-4 py-3">User</th>
              <th class="px-4 py-3">Tags</th>
              <th class="px-4 py-3">Plan & Quota</th>
              <th class="px-4 py-3">Default PIN</th>
              <th class="px-4 py-3">Active / Total / Deals</th>
              <th class="px-4 py-3">Last Activity</th>
              <th class="px-4 py-3 text-right">Actions</th>
            </tr>
          </thead>
          <tbody id="users-tbody" class="divide-y divide-slate-800/70"></tbody>
        </table>
      </div>
    </section>

    <!-- TAB 3: ALERT HISTORY LOG -->
    <section id="panel-alerts" class="hidden space-y-4">
      <div class="flex flex-wrap items-center justify-between gap-3 bg-slate-900 border border-slate-800 rounded-xl p-3.5">
        <div class="text-sm font-semibold text-slate-200">Complete Notification Delivery Log</div>
        <select id="alert-type-filter" onchange="loadAlerts()" class="px-3 py-1.5 rounded-lg bg-slate-950 border border-slate-700 text-xs text-white">
          <option value="all">All Alert Types</option>
          <option value="price_drop">Price Drop (Target Hit)</option>
          <option value="rate_drop">Rate Drop (Above Target)</option>
          <option value="best_price_changed">Best Price Changed Digest</option>
          <option value="restock">Back in Stock</option>
          <option value="out_of_stock">Out of Stock</option>
          <option value="offer_change">Offer / Deal</option>
          <option value="multi_pin">Multi-PIN Availability</option>
          <option value="direct">Direct Admin Message</option>
          <option value="broadcast">Admin Broadcast</option>
        </select>
      </div>
      <div class="bg-slate-900 border border-slate-800 rounded-2xl overflow-hidden">
        <div class="overflow-x-auto">
          <table class="w-full text-left text-sm">
            <thead class="bg-slate-950/70 text-slate-400 text-xs uppercase border-b border-slate-800">
              <tr>
                <th class="px-4 py-3">Time</th>
                <th class="px-4 py-3">Type</th>
                <th class="px-4 py-3">User</th>
                <th class="px-4 py-3">Platform / Product</th>
                <th class="px-4 py-3">Message Preview</th>
                <th class="px-4 py-3">Status</th>
              </tr>
            </thead>
            <tbody id="alerts-tbody" class="divide-y divide-slate-800/70"></tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- TAB 4: SYSTEM & PROXY HEALTH -->
    <section id="panel-health" class="hidden space-y-5">
      <!-- Webshare Proxy Widget -->
      <div class="bg-slate-900 border border-slate-800 rounded-2xl p-5">
        <div class="flex items-center justify-between mb-4">
          <div>
            <h3 class="text-base font-bold text-white">Webshare Rotating Proxy Usage</h3>
            <p class="text-xs text-slate-400">Live bandwidth, request volume & proxy success rate</p>
          </div>
          <button onclick="loadWebshare(true)" class="px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 text-xs text-slate-200 border border-slate-700">Refresh Proxy Stats</button>
        </div>
        <div id="webshare-widget" class="text-sm text-slate-400">Loading Webshare stats...</div>
      </div>

      <!-- Apify Monthly Budget Widget -->
      <div class="bg-slate-900 border border-slate-800 rounded-2xl p-5">
        <div class="flex items-center justify-between mb-4">
          <div>
            <h3 class="text-base font-bold text-white">Apify Monthly Credits (Blinkit & Zepto)</h3>
            <p class="text-xs text-slate-400">Tracks billing period spend against your safety cap (cached 60m)</p>
          </div>
          <button onclick="loadApify(true)" class="px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 text-xs text-slate-200 border border-slate-700">Refresh Apify Spend</button>
        </div>
        <div id="apify-widget" class="text-sm text-slate-400">Loading Apify usage...</div>
      </div>

      <!-- Scraper Platform Health -->
      <div class="bg-slate-900 border border-slate-800 rounded-2xl overflow-hidden">
        <div class="px-5 py-3.5 border-b border-slate-800 flex flex-wrap items-center justify-between gap-2">
          <h3 id="health-window-title" class="text-sm font-bold text-white">Per-Platform Scraper Health (Last 24 Hours)</h3>
          <div class="flex items-center gap-2">
            <div class="inline-flex rounded-lg bg-slate-950 border border-slate-800 p-0.5 text-xs">
              <button id="health-btn-1" onclick="setHealthWindow(1)" class="px-2.5 py-1 rounded-md text-slate-400 hover:text-white transition">1 Hour</button>
              <button id="health-btn-24" onclick="setHealthWindow(24)" class="px-2.5 py-1 rounded-md bg-blue-600 text-white font-semibold transition">24 Hours</button>
              <button id="health-btn-168" onclick="setHealthWindow(168)" class="px-2.5 py-1 rounded-md text-slate-400 hover:text-white transition">7 Days</button>
            </div>
            <button onclick="loadHealth()" class="text-xs text-blue-400 hover:underline ml-1">Reload</button>
          </div>
        </div>
        <div class="overflow-x-auto">
          <table class="w-full text-left text-sm">
            <thead class="bg-slate-950/70 text-slate-400 text-xs uppercase border-b border-slate-800">
              <tr>
                <th class="px-4 py-3">Platform</th>
                <th class="px-4 py-3">Total Runs</th>
                <th class="px-4 py-3">Succeeded</th>
                <th class="px-4 py-3">Failed</th>
                <th class="px-4 py-3">Success Rate</th>
                <th class="px-4 py-3">Avg Latency</th>
                <th class="px-4 py-3">Last Run</th>
              </tr>
            </thead>
            <tbody id="health-platforms-tbody" class="divide-y divide-slate-800/70"></tbody>
          </table>
        </div>
      </div>

      <!-- Recent Error / CAPTCHA Logs -->
      <div class="bg-slate-900 border border-slate-800 rounded-2xl overflow-hidden">
        <div class="px-5 py-3.5 border-b border-slate-800">
          <h3 class="text-sm font-bold text-white">Recent Scraper Errors & CAPTCHA Blocks <span id="health-errors-window" class="text-xs font-normal text-slate-400 ml-1">(Last 24 Hours)</span></h3>
        </div>
        <div class="overflow-x-auto">
          <table class="w-full text-left text-sm">
            <thead class="bg-slate-950/70 text-slate-400 text-xs uppercase border-b border-slate-800">
              <tr>
                <th class="px-4 py-3">Time</th>
                <th class="px-4 py-3">Platform</th>
                <th class="px-4 py-3">Latency</th>
                <th class="px-4 py-3">URL</th>
                <th class="px-4 py-3">Error</th>
              </tr>
            </thead>
            <tbody id="health-errors-tbody" class="divide-y divide-slate-800/70"></tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- TAB 5: BROADCAST & RUNTIME SETTINGS (ADMIN ONLY) -->
    {% if is_admin %}
    <section id="panel-ops" class="hidden grid grid-cols-1 lg:grid-cols-2 gap-5">
      <!-- Telegram Direct / Broadcast Card -->
      <div class="bg-slate-900 border border-slate-800 rounded-2xl p-5 space-y-4">
        <h3 class="text-base font-bold text-white">Send Telegram Announcement / Deal Alert</h3>
        <div class="flex gap-4 text-xs">
          <label class="flex items-center gap-2 cursor-pointer">
            <input type="radio" name="tg-mode" value="single" checked onchange="toggleBroadcastUser()" />
            <span>Single User ID</span>
          </label>
          <label class="flex items-center gap-2 cursor-pointer">
            <input type="radio" name="tg-mode" value="broadcast" onchange="toggleBroadcastUser()" />
            <span class="text-amber-300 font-semibold">Broadcast to All Active Users</span>
          </label>
        </div>
        <div id="tg-userid-wrap">
          <label class="block text-xs text-slate-400 mb-1">Target Telegram User ID</label>
          <input id="tg-user-id" type="number" placeholder="e.g. 5642279207" class="w-full px-3 py-2 rounded-lg bg-slate-950 border border-slate-700 text-sm text-white" />
        </div>
        <div>
          <label class="block text-xs text-slate-400 mb-1">Message (HTML supported: &lt;b&gt;, &lt;code&gt;, &lt;a href="..."&gt;)</label>
          <textarea id="tg-message" rows="5" placeholder="🔥 Flash Deal Alert! Check Amazon right now..." class="w-full px-3 py-2 rounded-lg bg-slate-950 border border-slate-700 text-sm text-white"></textarea>
        </div>
        <div class="flex items-center justify-between">
          <span id="tg-send-result" class="text-xs text-slate-400"></span>
          <button onclick="sendTelegramMessage()" class="px-4 py-2 rounded-lg bg-blue-600 hover:bg-blue-500 text-xs font-semibold text-white">Send via Bot</button>
        </div>
      </div>

      <!-- Runtime Settings Card -->
      <div class="bg-slate-900 border border-slate-800 rounded-2xl p-5 space-y-4">
        <h3 class="text-base font-bold text-white">Runtime Bot Controls (No Restart Needed)</h3>
        <div>
          <label class="block text-xs text-slate-400 mb-1">Background Polling Interval</label>
          <div class="flex gap-2">
            <select id="setting-interval-preset" onchange="document.getElementById('setting-interval').value=this.value" class="px-3 py-2 rounded-lg bg-slate-950 border border-slate-700 text-sm text-white">
              <option value="300">Every 5 minutes (300s)</option>
              <option value="900">Every 15 minutes (900s)</option>
              <option value="1800">Every 30 minutes (1800s)</option>
              <option value="3600">Every 1 hour (3600s)</option>
            </select>
            <input id="setting-interval" type="number" min="60" class="w-32 px-3 py-2 rounded-lg bg-slate-950 border border-slate-700 text-sm text-white" />
          </div>
          <p class="text-[11px] text-slate-500 mt-1">Applied automatically on the next check cycle (min 60s).</p>
        </div>

        <div class="flex items-center justify-between p-3 rounded-xl bg-slate-950 border border-slate-800">
          <div>
            <p class="text-sm font-medium text-white">Background Price Polling</p>
            <p class="text-xs text-slate-400">Pause scheduled scraping during maintenance without stopping bot</p>
          </div>
          <label class="inline-flex items-center gap-2 cursor-pointer text-xs">
            <input id="setting-paused" type="checkbox" class="w-4 h-4 accent-rose-500" />
            <span class="text-rose-300 font-semibold">Pause Polling</span>
          </label>
        </div>

        <div>
          <label class="block text-xs text-slate-400 mb-1">Blinkit & Zepto Polling Interval (Cost Saver)</label>
          <div class="flex gap-2">
            <select id="setting-apify-preset" onchange="document.getElementById('setting-apify-interval').value=this.value" class="px-3 py-2 rounded-lg bg-slate-950 border border-slate-700 text-sm text-white">
              <option value="14400">Every 4 hours (14400s)</option>
              <option value="21600">Every 6 hours (21600s)</option>
              <option value="28800">Every 8 hours (28800s)</option>
              <option value="43200">Every 12 hours (43200s)</option>
            </select>
            <input id="setting-apify-interval" type="number" min="900" class="w-32 px-3 py-2 rounded-lg bg-slate-950 border border-slate-700 text-sm text-white" />
          </div>
          <p class="text-[11px] text-slate-500 mt-1">Min 900s. Amazon/Flipkart/Swiggy continue using the main interval.</p>
        </div>

        <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
          <div>
            <label class="block text-xs text-slate-400 mb-1">Apify Monthly Budget Cap ($ USD)</label>
            <input id="setting-apify-budget" type="number" min="0.50" step="0.25" class="w-36 px-3 py-2 rounded-lg bg-slate-950 border border-slate-700 text-sm text-white" />
            <p class="text-[11px] text-slate-500 mt-1">Pauses Blinkit/Zepto polling once reached.</p>
          </div>
          <div>
            <label class="block text-xs text-slate-400 mb-1">Default Free Plan Product Quota</label>
            <div class="flex items-center gap-3">
              <input id="setting-free-limit" type="number" min="0" class="w-32 px-3 py-2 rounded-lg bg-slate-950 border border-slate-700 text-sm text-white" />
              <span class="text-[11px] text-slate-400">0 = Unlimited</span>
            </div>
          </div>
        </div>

        <div class="flex items-center justify-between pt-2">
          <span id="settings-save-status" class="text-xs text-emerald-400"></span>
          <button onclick="saveRuntimeSettings()" class="px-4 py-2 rounded-lg bg-emerald-600 hover:bg-emerald-500 text-xs font-semibold text-white">Save Runtime Settings</button>
        </div>
      </div>
    </section>
    {% endif %}
  </main>

  <!-- MODAL: ADD PRODUCT (ADMIN) -->
  <div id="modal-add" class="hidden fixed inset-0 z-50 bg-black/75 flex items-center justify-center p-4">
    <div class="w-full max-w-lg bg-slate-900 border border-slate-700 rounded-2xl p-6 space-y-4 shadow-2xl">
      <div class="flex justify-between items-center">
        <h3 class="text-lg font-bold text-white">Add Tracked Product for User</h3>
        <button onclick="closeModal('modal-add')" class="text-slate-400 hover:text-white text-xl">&times;</button>
      </div>
      <div class="space-y-3 text-sm">
        <div>
          <label class="block text-xs text-slate-400 mb-1">Product URL (Amazon, Flipkart, Croma, Reliance, etc.)</label>
          <input id="add-url" class="w-full px-3 py-2 rounded-lg bg-slate-950 border border-slate-700 text-white" placeholder="https://www.amazon.in/dp/..." />
        </div>
        <div class="grid grid-cols-2 gap-3">
          <div>
            <label class="block text-xs text-slate-400 mb-1">Target Price (₹ or 999999999 restock)</label>
            <input id="add-target" type="number" step="0.01" class="w-full px-3 py-2 rounded-lg bg-slate-950 border border-slate-700 text-white" placeholder="25000" />
          </div>
          <div>
            <label class="block text-xs text-slate-400 mb-1">Telegram User ID</label>
            <input id="add-userid" type="number" class="w-full px-3 py-2 rounded-lg bg-slate-950 border border-slate-700 text-white" placeholder="5642279207" />
          </div>
        </div>
        <div>
          <label class="block text-xs text-slate-400 mb-1">Delivery PIN Code(s) (comma separated)</label>
          <input id="add-pins" class="w-full px-3 py-2 rounded-lg bg-slate-950 border border-slate-700 text-white" value="110001" placeholder="110001, 400001" />
        </div>
      </div>
      <div id="add-status" class="text-xs text-slate-400"></div>
      <div class="flex justify-end gap-2">
        <button onclick="closeModal('modal-add')" class="px-4 py-2 rounded-lg bg-slate-800 text-xs text-slate-300">Cancel</button>
        <button id="btn-submit-add" onclick="submitAddProduct()" class="px-4 py-2 rounded-lg bg-blue-600 hover:bg-blue-500 text-xs font-semibold text-white">Scrape & Start Tracking</button>
      </div>
    </div>
  </div>

  <!-- MODAL: PRICE HISTORY CHART -->
  <div id="modal-history" class="hidden fixed inset-0 z-50 bg-black/75 flex items-center justify-center p-4">
    <div class="w-full max-w-2xl bg-slate-900 border border-slate-700 rounded-2xl p-6 space-y-4 shadow-2xl">
      <div class="flex justify-between items-start gap-4">
        <div>
          <h3 id="history-title" class="text-base font-bold text-white">Price History</h3>
          <p id="history-subtitle" class="text-xs text-slate-400 mt-0.5"></p>
        </div>
        <button onclick="closeModal('modal-history')" class="text-slate-400 hover:text-white text-xl">&times;</button>
      </div>
      <div class="h-72"><canvas id="priceHistoryCanvas"></canvas></div>
    </div>
  </div>

  <!-- MODAL: SELLERS & OFFERS VIEWER -->
  <div id="modal-details" class="hidden fixed inset-0 z-50 bg-black/75 flex items-center justify-center p-4">
    <div class="w-full max-w-2xl max-h-[85vh] overflow-y-auto bg-slate-900 border border-slate-700 rounded-2xl p-6 space-y-4 shadow-2xl">
      <div class="flex justify-between items-start gap-4">
        <div>
          <h3 id="details-title" class="text-base font-bold text-white">Sellers & Active Offers</h3>
          <p id="details-subtitle" class="text-xs text-slate-400 mt-0.5"></p>
        </div>
        <button onclick="closeModal('modal-details')" class="text-slate-400 hover:text-white text-xl">&times;</button>
      </div>
      <div>
        <h4 class="text-xs font-bold uppercase text-cyan-400 mb-2">Sellers & Buy Box Comparison</h4>
        <div id="details-sellers" class="space-y-1.5 text-sm"></div>
      </div>
      <div>
        <h4 class="text-xs font-bold uppercase text-emerald-400 mb-2">Active Bank / Coupon / EMI Offers</h4>
        <div id="details-offers" class="space-y-1.5 text-sm"></div>
      </div>
    </div>
  </div>

  <script>
    const IS_ADMIN = {{ 'true' if is_admin else 'false' }};
    let selectedUserId = null;
    let platformChart = null;
    let pinChart = null;
    let priceHistoryChart = null;
    let productsById = {};

    function esc(s) {
      return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    }
    function fmtIST(ts) {
      if (!ts) return '—';
      const s = String(ts).trim();
      const m = s.match(/^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?/);
      if (!m) return s;
      const ms = Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +(m[6] || 0)) + (330 * 60 * 1000);
      const d = new Date(ms);
      const pad = n => String(n).padStart(2, '0');
      return `${d.getUTCFullYear()}-${pad(d.getUTCMonth()+1)}-${pad(d.getUTCDate())} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())} IST`;
    }
    function fmtPrice(v, cur='₹') {
      if (v === null || v === undefined || v >= 999999990) return 'Restock Only';
      return `${cur}${Number(v).toLocaleString('en-IN', {maximumFractionDigits: 2})}`;
    }
    function closeModal(id) { document.getElementById(id).classList.add('hidden'); }

    function switchTab(tab) {
      const tabs = IS_ADMIN ? ['products','users','alerts','health','ops'] : ['products','users','alerts','health'];
      for (const t of tabs) {
        const panel = document.getElementById(`panel-${t}`);
        const btn = document.getElementById(`tab-${t}`);
        if (!panel || !btn) continue;
        panel.classList.toggle('hidden', t !== tab);
        btn.className = t === tab
          ? 'px-4 py-2 rounded-lg text-sm font-semibold bg-blue-600 text-white'
          : 'px-4 py-2 rounded-lg text-sm font-semibold bg-slate-900 text-slate-400 hover:text-white';
      }
      if (tab === 'users') loadUsers();
      if (tab === 'alerts') loadAlerts();
      if (tab === 'health') { loadWebshare(false); loadApify(false); loadHealth(); }
      if (tab === 'ops' && IS_ADMIN) loadRuntimeSettings();
    }

    async function loadStats() {
      const res = await fetch('/api/stats');
      if (!res.ok) return;
      const d = await res.json();
      document.getElementById('stat-users').textContent = d.total_users;
      document.getElementById('stat-active').textContent = d.active_items;
      document.getElementById('stat-stock').textContent = `${d.in_stock_active} / ${d.oos_active}`;
      document.getElementById('stat-triggered').textContent = d.triggered_items;
      document.getElementById('stat-savings').textContent = `₹${Number(d.potential_savings || 0).toLocaleString('en-IN', {maximumFractionDigits: 0})}`;
      document.getElementById('stat-alerts-count').textContent = d.total_alert_logs ?? d.triggered_items;

      const pLabels = (d.platforms || []).map(x => x.platform);
      const pCounts = (d.platforms || []).map(x => x.active);
      if (platformChart) platformChart.destroy();
      platformChart = new Chart(document.getElementById('platformChart'), {
        type: 'bar',
        data: { labels: pLabels, datasets: [{ label: 'Active Products', data: pCounts, backgroundColor: '#3b82f6', borderRadius: 6 }] },
        options: { responsive: true, maintainAspectRatio: false, plugins: { legend: { display: false } }, scales: { x: { ticks: { color: '#94a3b8' }, grid: { display: false } }, y: { ticks: { color: '#94a3b8', precision: 0 }, grid: { color: '#1e293b' } } } }
      });

      const pinLabels = (d.top_pincodes || []).map(x => x.pincode);
      const pinCounts = (d.top_pincodes || []).map(x => x.count);
      if (pinChart) pinChart.destroy();
      pinChart = new Chart(document.getElementById('pinChart'), {
        type: 'bar',
        data: { labels: pinLabels, datasets: [{ label: 'Tracked Items', data: pinCounts, backgroundColor: '#06b6d4', borderRadius: 6 }] },
        options: { indexAxis: 'y', responsive: true, maintainAspectRatio: false, plugins: { legend: { display: false } }, scales: { x: { ticks: { color: '#94a3b8', precision: 0 }, grid: { color: '#1e293b' } }, y: { ticks: { color: '#94a3b8' }, grid: { display: false } } } }
      });
    }

    async function loadProducts() {
      const status = document.getElementById('filter-status').value;
      const platform = document.getElementById('filter-platform').value;
      const search = document.getElementById('filter-search').value;
      const qs = new URLSearchParams({ status, platform, search });
      if (selectedUserId !== null) qs.set('user_id', selectedUserId);

      const res = await fetch(`/api/products?${qs.toString()}`);
      if (!res.ok) return;
      const d = await res.json();
      const tbody = document.getElementById('products-tbody');
      productsById = {};
      if (!d.products.length) {
        tbody.innerHTML = '<tr><td colspan="8" class="px-4 py-8 text-center text-slate-500">No tracked products match these filters.</td></tr>';
        return;
      }
      tbody.innerHTML = d.products.map(p => {
        productsById[p.id] = p;
        const stockBadge = p.is_in_stock
          ? '<span class="px-2 py-0.5 rounded-full text-[11px] bg-emerald-500/20 text-emerald-300 border border-emerald-500/30">In Stock</span>'
          : '<span class="px-2 py-0.5 rounded-full text-[11px] bg-rose-500/20 text-rose-300 border border-rose-500/30">OOS</span>';
        const stateBadge = p.triggered_at
          ? '<span class="px-2 py-0.5 rounded-full text-[11px] bg-purple-500/20 text-purple-300">Triggered</span>'
          : (p.is_active ? '<span class="px-2 py-0.5 rounded-full text-[11px] bg-blue-500/20 text-blue-300">Active</span>' : '<span class="px-2 py-0.5 rounded-full text-[11px] bg-slate-700 text-slate-300">Stopped</span>');

        const userLabel = p.first_name || p.username ? `${esc(p.first_name || '')} ${p.username ? '(@'+esc(p.username)+')' : ''}` : `#${p.user_id}`;
        const sellersCount = (p.sellers || []).length;
        const offersCount = (p.offers || []).length;

        const targetEditBtn = IS_ADMIN ? `<button onclick="editTarget(${p.id}, ${p.target_price})" class="text-[11px] text-slate-400 hover:text-cyan-300 underline ml-1">Edit</button>` : '';
        const pinEditBtn = IS_ADMIN ? `<button onclick="editPins(${p.id}, '${esc(p.pincode)}')" class="text-[11px] text-slate-400 hover:text-blue-300 underline ml-1">Edit</button>` : '';

        const actionBtns = IS_ADMIN ? `
          <button id="chk-btn-${p.id}" onclick="forceCheck(${p.id})" class="px-2 py-1 rounded bg-indigo-600/25 hover:bg-indigo-600/45 text-indigo-200 text-xs">⚡ Check</button>
          ${p.is_active
            ? `<button onclick="deleteProduct(${p.id})" class="px-2 py-1 rounded bg-rose-600/20 hover:bg-rose-600/40 text-rose-300 text-xs">Stop</button>`
            : `<button onclick="reactivateProduct(${p.id})" class="px-2 py-1 rounded bg-emerald-600/20 hover:bg-emerald-600/40 text-emerald-300 text-xs">Resume</button>`}
        ` : `<span class="text-[11px] text-slate-500">View Only</span>`;

        return `<tr class="hover:bg-slate-800/40 transition">
          <td class="px-4 py-3 max-w-xs">
            <a href="${esc(p.url)}" target="_blank" class="font-medium text-white hover:text-blue-400 line-clamp-2">${esc(p.title)}</a>
            <div class="flex items-center gap-2 mt-1">${stateBadge}<span class="text-[11px] text-slate-500 font-mono">#${p.id}</span></div>
          </td>
          <td class="px-4 py-3 whitespace-nowrap text-xs font-medium text-slate-200">${esc(p.platform)}</td>
          <td class="px-4 py-3 whitespace-nowrap">
            <button onclick="filterByUser(${p.user_id})" class="text-left group">
              <div class="text-xs font-semibold text-blue-400 group-hover:underline">${userLabel}</div>
              <div class="text-[11px] text-slate-500 font-mono">ID ${p.user_id} • ${(p.user_plan||'free').toUpperCase()}</div>
            </button>
          </td>
          <td class="px-4 py-3 whitespace-nowrap">
            <div class="font-semibold text-white">${fmtPrice(p.current_price, p.currency)}</div>
            <div class="text-[11px] text-emerald-400">Low: ${fmtPrice(p.lowest_price ?? p.current_price, p.currency)}</div>
            <button onclick="openHistoryModal(${p.id})" class="mt-0.5 text-[11px] text-cyan-400 hover:underline">📈 Price Graph</button>
          </td>
          <td class="px-4 py-3 whitespace-nowrap">
            <span class="font-medium text-cyan-300">${fmtPrice(p.target_price, p.currency)}</span>${targetEditBtn}
          </td>
          <td class="px-4 py-3">
            <div class="flex items-center gap-1.5 mb-1">${stockBadge}</div>
            <span class="font-mono text-xs text-slate-300">${esc((p.pincodes || []).join(', '))}</span>${pinEditBtn}
          </td>
          <td class="px-4 py-3 whitespace-nowrap">
            <button onclick="openDetailsModal(${p.id})" class="px-2.5 py-1 rounded-lg bg-slate-800 hover:bg-slate-700 border border-slate-700 text-xs text-slate-200">
              ${sellersCount} Seller(s) • ${offersCount} Offer(s)
            </button>
          </td>
          <td class="px-4 py-3 whitespace-nowrap text-right space-x-1">${actionBtns}</td>
        </tr>`;
      }).join('');
    }

    async function loadUsers() {
      const res = await fetch('/api/users');
      if (!res.ok) return;
      const d = await res.json();
      const tbody = document.getElementById('users-tbody');
      tbody.innerHTML = (d.users || []).map(u => {
        const displayName = u.first_name || u.username ? `${esc(u.first_name||'')} ${u.username ? '(@'+esc(u.username)+')' : ''}` : `User #${u.user_id}`;
        const planBadge = u.plan === 'vip'
          ? '<span class="px-2 py-0.5 rounded-full text-[11px] bg-purple-500/20 text-purple-300 border border-purple-500/40 font-bold">VIP UNLIMITED</span>'
          : (u.max_products === 0
              ? `<span class="px-2 py-0.5 rounded-full text-[11px] bg-slate-800 text-slate-300">FREE (Unlimited)</span>`
              : `<span class="px-2 py-0.5 rounded-full text-[11px] bg-slate-800 text-slate-300">FREE (${u.active_products}/${u.max_products})</span>`);
        const adminCtrls = IS_ADMIN ? `
          <button onclick="editUserPlan(${u.user_id}, '${esc(u.plan)}', ${u.max_products}, '${esc(u.tags||'')}')" class="px-2.5 py-1 rounded bg-purple-600/25 hover:bg-purple-600/45 text-purple-200 text-xs mr-1">Plan / Tag</button>
          <button onclick="prefillTelegramUser(${u.user_id})" class="px-2.5 py-1 rounded bg-slate-800 hover:bg-slate-700 text-slate-200 text-xs mr-1">Message</button>
        ` : '';
        return `<tr class="hover:bg-slate-800/40">
          <td class="px-4 py-3">
            <div class="font-semibold text-white">${displayName}</div>
            <div class="text-xs font-mono text-slate-400">ID: ${u.user_id}</div>
          </td>
          <td class="px-4 py-3 text-xs text-cyan-300">${esc(u.tags || '—')}</td>
          <td class="px-4 py-3">${planBadge}</td>
          <td class="px-4 py-3 font-mono text-xs text-slate-300">${esc(u.default_pincode)}</td>
          <td class="px-4 py-3 text-xs"><span class="text-blue-400 font-bold">${u.active_products}</span> / ${u.total_products} • <span class="text-purple-400">${u.triggered_alerts} hits</span></td>
          <td class="px-4 py-3 text-xs text-slate-400">${esc(fmtIST(u.last_tracked_at))}</td>
          <td class="px-4 py-3 text-right whitespace-nowrap">${adminCtrls}<button onclick="filterByUser(${u.user_id})" class="px-2.5 py-1 rounded bg-blue-600/20 hover:bg-blue-600/40 text-blue-300 text-xs">View Items</button></td>
        </tr>`;
      }).join('') || '<tr><td colspan="7" class="px-4 py-6 text-center text-slate-500">No users yet.</td></tr>';
    }

    async function loadAlerts() {
      const type = document.getElementById('alert-type-filter').value;
      const res = await fetch(`/api/alerts?type=${encodeURIComponent(type)}`);
      if (!res.ok) return;
      const d = await res.json();
      const tbody = document.getElementById('alerts-tbody');
      tbody.innerHTML = (d.alerts || []).map(a => {
        const badge = a.delivery_status === 'sent'
          ? '<span class="px-2 py-0.5 rounded-full text-[11px] bg-emerald-500/20 text-emerald-300">Sent</span>'
          : `<span title="${esc(a.error_text||'')}" class="px-2 py-0.5 rounded-full text-[11px] bg-rose-500/20 text-rose-300">Failed</span>`;
        const ulabel = a.first_name || a.username ? `${esc(a.first_name||'')} ${a.username ? '@'+esc(a.username) : ''}` : `#${a.user_id}`;
        return `<tr class="hover:bg-slate-800/40 text-xs">
          <td class="px-4 py-3 whitespace-nowrap text-slate-400">${esc(fmtIST(a.created_at))}</td>
          <td class="px-4 py-3 whitespace-nowrap font-semibold uppercase text-cyan-300">${esc(a.alert_type)}</td>
          <td class="px-4 py-3 whitespace-nowrap text-slate-200">${ulabel}<div class="text-[10px] text-slate-500 font-mono">${a.user_id}</div></td>
          <td class="px-4 py-3 max-w-[200px]"><div class="font-semibold text-white">${esc(a.platform || 'Admin')}</div><div class="text-slate-400 truncate">${esc(a.title || '')}</div></td>
          <td class="px-4 py-3 max-w-md text-slate-300 line-clamp-2">${esc(a.message_preview || '')}</td>
          <td class="px-4 py-3 whitespace-nowrap">${badge}</td>
        </tr>`;
      }).join('') || '<tr><td colspan="6" class="px-4 py-6 text-center text-slate-500">No alerts logged yet. Alerts sent from now onward will appear here.</td></tr>';
    }

    async function loadWebshare(refresh=false) {
      const el = document.getElementById('webshare-widget');
      el.innerHTML = '<span class="text-slate-400">Fetching live Webshare proxy usage...</span>';
      const res = await fetch(`/api/webshare${refresh ? '?refresh=1' : ''}`);
      if (!res.ok) return;
      const w = await res.json();
      if (!w.configured || !w.ok) {
        el.innerHTML = `<div class="p-3 rounded-lg bg-slate-950 border border-slate-800 text-amber-300 text-xs">${esc(w.error || 'Webshare stats unavailable')}</div>`;
        return;
      }
      const pct = Math.min(100, Math.round((w.bandwidth_gb / Math.max(0.01, w.bandwidth_limit_gb)) * 100));
      const rotBanner = (w.accounts && w.accounts.length > 0) ? `
        <div class="flex flex-wrap items-center justify-between gap-2 mb-3 px-3 py-2 rounded-xl bg-slate-950 border border-slate-800 text-xs">
          <div class="flex flex-wrap items-center gap-2">
            <span class="px-2 py-0.5 rounded bg-blue-500/20 border border-blue-500/40 text-blue-300 font-semibold">Active: ${esc(w.active_label || w.active_slot || 'default')}</span>
            <span class="text-slate-400">Next ${esc(w.rotation_days || 15)}-day switch: <strong class="text-slate-200">${esc(w.next_switch_date || '')}</strong> (${esc(w.days_until_switch ?? '')}d)</span>
          </div>
          <div class="text-slate-300">Combined remaining: <strong class="text-cyan-400">${esc(w.combined_remaining_gb ?? w.bandwidth_remaining_gb)} / ${esc(w.combined_limit_gb ?? w.bandwidth_limit_gb)} GB</strong></div>
        </div>` : '';
      const accCards = (w.accounts && w.accounts.length > 1) ? `
        <div class="grid grid-cols-1 md:grid-cols-2 gap-2.5 mt-3">
          ${w.accounts.map(a => {
            const exhausted = !a.ok || Number(a.bandwidth_remaining_gb || 0) <= 0.001;
            const badge = a.is_active
              ? '<span class="px-2 py-0.5 rounded bg-emerald-500/20 text-emerald-300 border border-emerald-500/40">ACTIVE</span>'
              : (exhausted
                  ? '<span class="px-2 py-0.5 rounded bg-rose-500/20 text-rose-300 border border-rose-500/40">EXHAUSTED</span>'
                  : '<span class="px-2 py-0.5 rounded bg-slate-800 text-slate-300 border border-slate-700">STANDBY</span>');
            return `<div class="p-2.5 rounded-xl bg-slate-950 border border-slate-800 flex items-center justify-between text-xs">
              <div>
                <div class="font-semibold text-white">${esc(a.label)}</div>
                <div class="text-[11px] text-slate-400">${a.ok ? `${a.bandwidth_mb} MB / ${a.bandwidth_limit_gb} GB · ${a.bandwidth_remaining_gb} GB left` : esc(a.error || 'Unavailable')}</div>
              </div>
              ${badge}
            </div>`;
          }).join('')}
        </div>` : '';
      el.innerHTML = `
        ${rotBanner}
        <div class="grid grid-cols-2 md:grid-cols-4 gap-3 mb-3">
          <div class="p-3 rounded-xl bg-slate-950 border border-slate-800">
            <div class="text-xs text-slate-400">Bandwidth Used (${esc(w.active_label || 'Active')})</div>
            <div class="text-lg font-bold text-white">${w.bandwidth_mb} MB <span class="text-xs text-slate-400">/ ${w.bandwidth_limit_gb} GB</span></div>
          </div>
          <div class="p-3 rounded-xl bg-slate-950 border border-slate-800">
            <div class="text-xs text-slate-400">Remaining Quota</div>
            <div class="text-lg font-bold text-cyan-400">${w.bandwidth_remaining_gb} GB</div>
          </div>
          <div class="p-3 rounded-xl bg-slate-950 border border-slate-800">
            <div class="text-xs text-slate-400">Proxy Success Rate</div>
            <div class="text-lg font-bold text-emerald-400">${w.success_rate}%</div>
            <div class="text-[11px] text-slate-500">${w.requests_successful} ok / ${w.requests_failed} fail</div>
          </div>
          <div class="p-3 rounded-xl bg-slate-950 border border-slate-800">
            <div class="text-xs text-slate-400">Active Pool</div>
            <div class="text-lg font-bold text-blue-400">${w.proxies_used} proxies</div>
            <div class="text-[11px] text-slate-500">${esc(w.plan_name || '')}</div>
          </div>
        </div>
        <div class="w-full h-2.5 rounded-full bg-slate-800 overflow-hidden">
          <div class="h-full bg-gradient-to-r from-blue-500 to-cyan-400" style="width:${pct}%"></div>
        </div>
        ${accCards}`;
    }

    let healthWindowHours = 24;
    function setHealthWindow(h) {
      healthWindowHours = h;
      loadHealth();
    }

    async function loadHealth() {
      const label = healthWindowHours === 1 ? 'Last 1 Hour' : (healthWindowHours === 168 ? 'Last 7 Days' : 'Last 24 Hours');
      const titleEl = document.getElementById('health-window-title');
      if (titleEl) titleEl.textContent = `Per-Platform Scraper Health (${label})`;
      const errWinEl = document.getElementById('health-errors-window');
      if (errWinEl) errWinEl.textContent = `(${label})`;
      [1, 24, 168].forEach(w => {
        const btn = document.getElementById(`health-btn-${w}`);
        if (!btn) return;
        btn.className = (w === healthWindowHours)
          ? 'px-2.5 py-1 rounded-md bg-blue-600 text-white font-semibold transition'
          : 'px-2.5 py-1 rounded-md text-slate-400 hover:text-white transition';
      });
      const res = await fetch(`/api/health-stats?hours=${healthWindowHours}`);
      if (!res.ok) return;
      const d = await res.json();
      document.getElementById('health-platforms-tbody').innerHTML = (d.platforms || []).map(p => {
        const clr = p.success_rate >= 85 ? 'text-emerald-400' : (p.success_rate >= 50 ? 'text-amber-400' : 'text-rose-400');
        return `<tr class="hover:bg-slate-800/40 text-xs">
          <td class="px-4 py-3 font-semibold text-white">${esc(p.platform)}</td>
          <td class="px-4 py-3">${p.total}</td>
          <td class="px-4 py-3 text-emerald-400">${p.ok}</td>
          <td class="px-4 py-3 text-rose-400">${p.failed}</td>
          <td class="px-4 py-3 font-bold ${clr}">${p.success_rate}%</td>
          <td class="px-4 py-3 text-slate-300">${p.avg_ms} ms</td>
          <td class="px-4 py-3 text-slate-400">${esc(fmtIST(p.last_at))}</td>
        </tr>`;
      }).join('') || `<tr><td colspan="7" class="px-4 py-6 text-center text-slate-500">No scrapes recorded yet in ${label.toLowerCase()}.</td></tr>`;

      document.getElementById('health-errors-tbody').innerHTML = (d.recent_errors || []).map(e => `
        <tr class="hover:bg-slate-800/40 text-xs">
          <td class="px-4 py-2.5 whitespace-nowrap text-slate-400">${esc(fmtIST(e.created_at))}</td>
          <td class="px-4 py-2.5 font-semibold text-rose-300">${esc(e.platform)}</td>
          <td class="px-4 py-2.5 text-slate-400">${e.duration_ms} ms</td>
          <td class="px-4 py-2.5 max-w-xs truncate"><a href="${esc(e.url)}" target="_blank" class="text-blue-400 hover:underline">${esc(e.url)}</a></td>
          <td class="px-4 py-2.5 text-amber-200">${esc(e.error_message)}</td>
        </tr>`).join('') || `<tr><td colspan="5" class="px-4 py-6 text-center text-slate-500">Zero scraper errors logged in ${label.toLowerCase()}.</td></tr>`;
    }

    async function loadRuntimeSettings() {
      const res = await fetch('/api/settings');
      if (!res.ok) return;
      const d = await res.json();
      const s = d.settings || {};
      const mins = Math.round(Number(s.check_interval || 900) / 60);
      const paused = (s.polling_paused === '1' || s.polling_paused === 'true');
      document.getElementById('nav-polling-status').innerHTML = paused
        ? '<span class="text-rose-400 font-semibold">Polling PAUSED</span>'
        : `Polling every ${mins}m`;
      if (IS_ADMIN) {
        const iv = document.getElementById('setting-interval');
        const ps = document.getElementById('setting-paused');
        const fl = document.getElementById('setting-free-limit');
        const aiv = document.getElementById('setting-apify-interval');
        const abg = document.getElementById('setting-apify-budget');
        if (iv) iv.value = s.check_interval || 900;
        if (ps) ps.checked = paused;
        if (fl) fl.value = (s.free_plan_limit !== undefined && s.free_plan_limit !== null) ? s.free_plan_limit : 0;
        if (aiv) aiv.value = s.apify_check_interval || 21600;
        if (abg) abg.value = s.apify_monthly_budget || '4.50';
      }
    }

    async function loadApify(refresh=false) {
      const el = document.getElementById('apify-widget');
      if (!el) return;
      el.innerHTML = '<span class="text-slate-400">Fetching Apify monthly usage...</span>';
      const res = await fetch(`/api/apify${refresh ? '?refresh=1' : ''}`);
      if (!res.ok) return;
      const a = await res.json();
      if (!a.configured || !a.ok) {
        el.innerHTML = `<div class="p-3 rounded-lg bg-slate-950 border border-slate-800 text-amber-300 text-xs">${esc(a.error || 'Apify usage unavailable')}</div>`;
        return;
      }
      const pct = Math.min(100, Math.round((a.used_usd / Math.max(0.01, a.budget_usd)) * 100));
      const statusBadge = a.within_budget
        ? '<span class="text-emerald-400 font-semibold">Within Budget</span>'
        : '<span class="text-rose-400 font-semibold">Budget Cap Reached (Paused)</span>';
      el.innerHTML = `
        <div class="grid grid-cols-2 md:grid-cols-4 gap-3 mb-3">
          <div class="p-3 rounded-xl bg-slate-950 border border-slate-800">
            <div class="text-xs text-slate-400">Month Spend</div>
            <div class="text-lg font-bold text-white">$${Number(a.used_usd).toFixed(4)} <span class="text-xs text-slate-400">/ $${Number(a.budget_usd).toFixed(2)}</span></div>
          </div>
          <div class="p-3 rounded-xl bg-slate-950 border border-slate-800">
            <div class="text-xs text-slate-400">Remaining Safe Cap</div>
            <div class="text-lg font-bold text-cyan-400">$${Number(a.remaining_usd).toFixed(2)}</div>
          </div>
          <div class="p-3 rounded-xl bg-slate-950 border border-slate-800 col-span-2">
            <div class="text-xs text-slate-400">Guard Status</div>
            <div class="text-sm mt-1">${statusBadge}</div>
          </div>
        </div>
        <div class="w-full h-2.5 rounded-full bg-slate-800 overflow-hidden">
          <div class="h-full ${a.within_budget ? 'bg-gradient-to-r from-emerald-500 to-cyan-400' : 'bg-rose-500'}" style="width:${pct}%"></div>
        </div>`;
    }

    async function saveRuntimeSettings() {
      const check_interval = Number(document.getElementById('setting-interval').value || 900);
      const polling_paused = document.getElementById('setting-paused').checked ? '1' : '0';
      const flRaw = document.getElementById('setting-free-limit').value;
      const free_plan_limit = flRaw === '' ? 0 : Math.max(0, Number(flRaw));
      const apify_check_interval = Math.max(900, Number(document.getElementById('setting-apify-interval').value || 21600));
      const apify_monthly_budget = Math.max(0.5, Number(document.getElementById('setting-apify-budget').value || 4.50));
      const res = await fetch('/api/settings', {
        method: 'POST', headers: {'Content-Type':'application/json'},
        body: JSON.stringify({ check_interval, polling_paused, free_plan_limit, apify_check_interval, apify_monthly_budget })
      });
      const st = document.getElementById('settings-save-status');
      if (res.ok) {
        st.textContent = 'Saved! Takes effect on next cycle.';
        loadRuntimeSettings();
      } else {
        st.textContent = 'Failed to save settings.';
      }
    }

    async function forceCheck(id) {
      const btn = document.getElementById(`chk-btn-${id}`);
      if (btn) { btn.disabled = true; btn.textContent = '⏳...'; }
      try {
        const res = await fetch(`/api/products/${id}/check`, { method: 'POST' });
        const d = await res.json();
        if (!res.ok) alert(d.error || 'Scrape failed');
        refreshAll();
      } finally {
        if (btn) { btn.disabled = false; btn.textContent = '⚡ Check'; }
      }
    }

    async function forceCheckAll() {
      if (!confirm('Trigger live scrape check for all active products in background?')) return;
      const res = await fetch('/api/products/check-all', { method: 'POST' });
      const d = await res.json();
      if (!res.ok) { alert(d.error || 'Failed to start check-all'); return; }
      const banner = document.getElementById('check-all-banner');
      banner.classList.remove('hidden');
      banner.textContent = `Checking ${d.total} active product(s)...`;
      const timer = setInterval(async () => {
        const sr = await fetch('/api/products/check-all/status');
        if (!sr.ok) { clearInterval(timer); return; }
        const st = await sr.json();
        banner.textContent = `Live Check Progress: ${st.done}/${st.total} completed (${st.updated} updated, ${st.failed} failed)${st.running ? '...' : ' — Done!'}`;
        if (!st.running) {
          clearInterval(timer);
          refreshAll();
        }
      }, 2500);
    }

    async function editTarget(id, currentTarget) {
      const next = prompt('Enter new target price (₹) or 999999999 for Restock-only:', currentTarget);
      if (next === null) return;
      const val = Number(next);
      if (isNaN(val) || val <= 0) { alert('Invalid target price'); return; }
      const res = await fetch(`/api/products/${id}/target`, {
        method: 'POST', headers: {'Content-Type':'application/json'},
        body: JSON.stringify({ target_price: val })
      });
      if (res.ok) refreshAll(); else alert('Update failed');
    }

    async function editPins(id, currentPins) {
      const next = prompt('Enter 6-digit PIN code(s), comma separated:', currentPins);
      if (next === null) return;
      const res = await fetch(`/api/products/${id}/pincode`, {
        method: 'POST', headers: {'Content-Type':'application/json'},
        body: JSON.stringify({ pincode: next })
      });
      if (res.ok) refreshAll(); else alert('Failed to update PINs');
    }

    async function deleteProduct(id) {
      if (!confirm(`Stop tracking product #${id}?`)) return;
      await fetch(`/api/products/${id}/delete`, { method: 'POST' });
      refreshAll();
    }

    async function reactivateProduct(id) {
      await fetch(`/api/products/${id}/reactivate`, { method: 'POST' });
      refreshAll();
    }

    function openAddModal() {
      document.getElementById('add-status').textContent = '';
      document.getElementById('modal-add').classList.remove('hidden');
    }

    async function submitAddProduct() {
      const url = document.getElementById('add-url').value.trim();
      const target_price = Number(document.getElementById('add-target').value);
      const user_id = Number(document.getElementById('add-userid').value);
      const pincode = document.getElementById('add-pins').value.trim();
      const st = document.getElementById('add-status');
      const btn = document.getElementById('btn-submit-add');
      if (!url || !target_price || !user_id) {
        st.textContent = 'URL, Target Price, and Telegram User ID are required.';
        return;
      }
      btn.disabled = true; btn.textContent = 'Scraping...';
      st.textContent = 'Scraping live product details & sellers, please wait...';
      try {
        const res = await fetch('/api/products/add', {
          method: 'POST', headers: {'Content-Type':'application/json'},
          body: JSON.stringify({ url, target_price, user_id, pincode })
        });
        const d = await res.json();
        if (!res.ok) {
          st.textContent = d.error || 'Failed to add product.';
        } else {
          closeModal('modal-add');
          document.getElementById('add-url').value = '';
          refreshAll();
        }
      } finally {
        btn.disabled = false; btn.textContent = 'Scrape & Start Tracking';
      }
    }

    async function openHistoryModal(id) {
      document.getElementById('modal-history').classList.remove('hidden');
      const res = await fetch(`/api/products/${id}/history`);
      if (!res.ok) return;
      const d = await res.json();
      const p = d.product || {};
      const hist = d.history || [];
      document.getElementById('history-title').textContent = p.title || `Product #${id}`;
      document.getElementById('history-subtitle').textContent = `${p.platform || ''} • Target: ${fmtPrice(p.target_price, p.currency)} • ${hist.length} snapshot(s)`;

      const labels = hist.map(h => fmtIST(h.recorded_at));
      const prices = hist.map(h => h.price);
      const datasets = [{
        label: `Tracked Price (${p.currency || '₹'})`,
        data: prices,
        borderColor: '#06b6d4',
        backgroundColor: 'rgba(6, 182, 212, 0.15)',
        fill: true,
        tension: 0.25,
      }];
      if (p.target_price && p.target_price < 999999990 && labels.length > 0) {
        datasets.push({
          label: 'Target Price',
          data: labels.map(() => p.target_price),
          borderColor: '#a855f7',
          borderDash: [6, 4],
          pointRadius: 0,
        });
      }
      if (priceHistoryChart) priceHistoryChart.destroy();
      priceHistoryChart = new Chart(document.getElementById('priceHistoryCanvas'), {
        type: 'line',
        data: { labels, datasets },
        options: {
          responsive: true, maintainAspectRatio: false,
          scales: {
            x: { ticks: { color: '#94a3b8', maxTicksLimit: 8 }, grid: { color: '#1e293b' } },
            y: { ticks: { color: '#94a3b8' }, grid: { color: '#1e293b' } }
          }
        }
      });
    }

    function openDetailsModal(id) {
      const p = productsById[id];
      if (!p) return;
      document.getElementById('details-title').textContent = p.title;
      document.getElementById('details-subtitle').textContent = `${p.platform} • Current: ${fmtPrice(p.current_price, p.currency)}`;

      const sellersEl = document.getElementById('details-sellers');
      const sellers = p.sellers || [];
      sellersEl.innerHTML = sellers.length ? sellers.map(s => `
        <div class="p-2.5 rounded-lg bg-slate-950 border border-slate-800 flex items-center justify-between gap-3">
          <div>
            <span class="font-semibold text-white">${esc(s.name || 'Seller')}</span>
            <span class="ml-2 text-xs text-slate-400">${esc(s.condition || '')}</span>
          </div>
          <div class="font-bold text-cyan-300">${esc(s.price || '')}</div>
        </div>`).join('') : '<div class="text-xs text-slate-500">No multi-seller comparison stored yet. Click ⚡ Check to fetch latest sellers.</div>';

      const offersEl = document.getElementById('details-offers');
      const offers = p.offers || [];
      offersEl.innerHTML = offers.length ? offers.map(o => `
        <div class="p-2.5 rounded-lg bg-slate-950 border border-slate-800 text-xs text-emerald-200">• ${esc(o)}</div>`
      ).join('') : '<div class="text-xs text-slate-500">No active bank/coupon offers stored for this item.</div>';

      document.getElementById('modal-details').classList.remove('hidden');
    }

    async function editUserPlan(uid, curPlan, curMax, curTags) {
      const plan = prompt(`Plan for user ${uid} ("free" or "vip"):`, curPlan);
      if (plan === null) return;
      const defaultMax = curPlan !== plan && plan.toLowerCase()==='vip' ? 9999 : (plan.toLowerCase()==='free' && curPlan.toLowerCase()==='vip' ? 0 : curMax);
      const maxStr = prompt('Max active tracked products (0 = inherit global limit, e.g. 5 or 9999 for VIP):', defaultMax);
      if (maxStr === null) return;
      const tags = prompt('CRM Tags / Notes (e.g. "Daisha, VIP Buyer"):', curTags);
      if (tags === null) return;
      const maxVal = maxStr.trim() === '' ? 0 : Math.max(0, Number(maxStr));
      const res = await fetch(`/api/users/${uid}/plan`, {
        method: 'POST', headers: {'Content-Type':'application/json'},
        body: JSON.stringify({ plan, max_products: maxVal, tags })
      });
      if (res.ok) loadUsers(); else alert('Failed to update user plan');
    }

    function prefillTelegramUser(uid) {
      switchTab('ops');
      document.querySelector('input[name="tg-mode"][value="single"]').checked = true;
      toggleBroadcastUser();
      document.getElementById('tg-user-id').value = uid;
    }

    function toggleBroadcastUser() {
      const mode = document.querySelector('input[name="tg-mode"]:checked').value;
      document.getElementById('tg-userid-wrap').classList.toggle('hidden', mode === 'broadcast');
    }

    async function sendTelegramMessage() {
      const mode = document.querySelector('input[name="tg-mode"]:checked').value;
      const user_id = document.getElementById('tg-user-id').value;
      const message = document.getElementById('tg-message').value.trim();
      const out = document.getElementById('tg-send-result');
      if (!message) { out.textContent = 'Enter a message first.'; return; }
      if (mode === 'single' && !user_id) { out.textContent = 'Enter a target User ID.'; return; }
      if (mode === 'broadcast' && !confirm('Send this message to ALL active Telegram users?')) return;
      out.textContent = 'Sending...';
      const res = await fetch('/api/telegram/send', {
        method: 'POST', headers: {'Content-Type':'application/json'},
        body: JSON.stringify({ mode, user_id, message })
      });
      const d = await res.json();
      if (res.ok) {
        out.textContent = `Delivered: ${d.sent} sent, ${d.failed} failed.`;
        document.getElementById('tg-message').value = '';
      } else {
        out.textContent = d.error || 'Failed to send.';
      }
    }

    function filterByUser(uid) {
      selectedUserId = uid;
      document.getElementById('user-filter-label').textContent = `User #${uid}`;
      document.getElementById('user-filter-chip').classList.remove('hidden');
      switchTab('products');
      loadProducts();
    }

    function clearUserFilter() {
      selectedUserId = null;
      document.getElementById('user-filter-chip').classList.add('hidden');
      loadProducts();
    }

    function refreshAll() {
      loadStats();
      loadProducts();
      loadRuntimeSettings();
    }

    refreshAll();
  </script>
</body>
</html>"""


@app.route("/health")
def health():
    return jsonify({"status": "ok", "service": "stockmighty-admin"})


@app.route("/login", methods=["GET", "POST"])
def login_page():
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = (request.form.get("password") or "").strip()
        if hmac.compare_digest(username, ADMIN_USERNAME) and hmac.compare_digest(password, ADMIN_PASSWORD):
            session["admin_logged_in"] = True
            session["role"] = "admin"
            session["username"] = username
            return redirect(url_for("dashboard"))
        if hmac.compare_digest(username, CLIENT_USERNAME) and hmac.compare_digest(password, CLIENT_PASSWORD):
            session["admin_logged_in"] = True
            session["role"] = "client"
            session["username"] = username
            return redirect(url_for("dashboard"))
        return render_template_string(LOGIN_HTML, error="Invalid username or password"), 401
    return render_template_string(LOGIN_HTML, error=None)


@app.route("/logout")
def logout_page():
    session.clear()
    return redirect(url_for("login_page"))


@app.route("/")
@login_required
def dashboard():
    settings = database.get_all_settings()
    try:
        iv_sec = int(settings.get("check_interval") or CHECK_INTERVAL)
    except (TypeError, ValueError):
        iv_sec = CHECK_INTERVAL
    role = session.get("role", "client")
    return render_template_string(
        DASHBOARD_HTML,
        using_default_pw=USING_DEFAULT_PASSWORD,
        interval_min=max(1, iv_sec // 60),
        role=role,
        is_admin=(role == "admin"),
    )


@app.route("/api/stats")
@login_required
def api_stats():
    return jsonify(database.get_admin_stats())


@app.route("/api/products")
@login_required
def api_products():
    status = request.args.get("status", "active")
    platform = request.args.get("platform", "all")
    search = request.args.get("search", "")
    user_id_raw = request.args.get("user_id")
    user_id = int(user_id_raw) if user_id_raw and user_id_raw.isdigit() else None
    rows = database.get_all_tracked_products_admin(status=status, platform=platform, search=search, user_id=user_id)
    return jsonify({"products": rows, "count": len(rows)})


@app.route("/api/users")
@login_required
def api_users():
    rows = database.get_all_users_summary()
    return jsonify({"users": rows, "count": len(rows)})


@app.route("/api/users/<int:user_id>/plan", methods=["POST"])
@login_required
@admin_only
def api_update_user_plan(user_id: int):
    payload = request.get_json(silent=True) or {}
    plan = payload.get("plan", "free")
    max_products = payload.get("max_products")
    tags = payload.get("tags")
    database.update_user_plan(user_id=user_id, plan=plan, max_products=max_products, tags=tags)
    return jsonify({"ok": True})


@app.route("/api/products/add", methods=["POST"])
@login_required
@admin_only
def api_add_product():
    payload = request.get_json(silent=True) or {}
    url = str(payload.get("url") or "").strip()
    pincode_raw = str(payload.get("pincode") or "").strip()
    try:
        user_id = int(payload.get("user_id"))
        target_price = float(payload.get("target_price"))
    except (TypeError, ValueError):
        return jsonify({"error": "Valid user_id and target_price are required"}), 400
    if not url or target_price <= 0:
        return jsonify({"error": "Product URL and positive target_price are required"}), 400

    pins = database.parse_pincodes(pincode_raw) or [database.get_user_pincode(user_id)]
    live = product_service.fetch_product(url, pincode=pins[0], include_sellers=True)
    if not live:
        return jsonify({"error": "Could not scrape product from that URL"}), 400

    normalized_pins = database.format_pincodes(pins)
    pid = database.add_tracked_product(
        user_id=user_id,
        chat_id=user_id,
        platform=live["platform"],
        item_id=live["item_id"],
        title=live["title"],
        url=live["url"],
        image_url=live.get("image_url"),
        target_price=target_price,
        current_price=float(live.get("price") or 0.0),
        currency=live.get("currency", "₹"),
        pincode=normalized_pins,
        is_in_stock=bool(live.get("in_stock", True)),
        offers=live.get("offers"),
        sellers=live.get("sellers"),
    )
    return jsonify({"ok": True, "product_id": pid, "product": database.get_product_by_id_admin(pid)})


@app.route("/api/products/<int:product_id>/check", methods=["POST"])
@login_required
@admin_only
def api_check_single_product(product_id: int):
    prod = database.get_product_by_id_admin(product_id)
    if not prod:
        return jsonify({"error": "Product not found"}), 404
    res = _scrape_and_update_product(prod)
    if not res.get("ok"):
        return jsonify(res), 502
    return jsonify(res)


@app.route("/api/products/check-all", methods=["POST"])
@login_required
@admin_only
def api_check_all_products():
    with _check_all_lock:
        if _check_all_state["running"]:
            return jsonify({"ok": True, "already_running": True, **_check_all_state})
        prods = database.get_all_active_products()[:50]
        _check_all_state.update({
            "running": True,
            "total": len(prods),
            "done": 0,
            "updated": 0,
            "failed": 0,
        })
    if prods:
        t = threading.Thread(target=_run_check_all_worker, args=(prods,), daemon=True, name="AdminCheckAll")
        t.start()
    else:
        with _check_all_lock:
            _check_all_state["running"] = False
    return jsonify({"ok": True, "started": True, "total": len(prods)})


@app.route("/api/products/check-all/status")
@login_required
def api_check_all_status():
    with _check_all_lock:
        return jsonify(dict(_check_all_state))


@app.route("/api/products/<int:product_id>/target", methods=["POST"])
@login_required
@admin_only
def api_update_target(product_id: int):
    payload = request.get_json(silent=True) or {}
    try:
        tp = float(payload.get("target_price"))
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid target price"}), 400
    if tp <= 0:
        return jsonify({"error": "Target price must be positive"}), 400
    ok = database.update_product_target_price(product_id, tp)
    return jsonify({"ok": ok})


@app.route("/api/products/<int:product_id>/history")
@login_required
def api_product_history(product_id: int):
    prod = database.get_product_by_id_admin(product_id)
    if not prod:
        return jsonify({"error": "Product not found"}), 404
    hist = database.get_price_history(product_id)
    return jsonify({"product": prod, "history": hist})


@app.route("/api/products/<int:product_id>/delete", methods=["POST"])
@login_required
@admin_only
def api_delete_product(product_id: int):
    ok = database.delete_tracked_product(product_id)
    return jsonify({"ok": ok})


@app.route("/api/products/<int:product_id>/reactivate", methods=["POST"])
@login_required
@admin_only
def api_reactivate_product(product_id: int):
    ok = database.reactivate_tracked_product(product_id)
    return jsonify({"ok": ok})


@app.route("/api/products/<int:product_id>/pincode", methods=["POST"])
@login_required
@admin_only
def api_update_pincode(product_id: int):
    payload = request.get_json(silent=True) or {}
    pin_raw = payload.get("pincode", "")
    parsed = database.parse_pincodes(pin_raw)
    if not parsed:
        return jsonify({"error": "Provide at least one valid 6-digit Indian PIN code"}), 400
    ok = database.update_product_pincode(product_id, parsed)
    return jsonify({"ok": ok, "pincodes": parsed})


@app.route("/api/alerts")
@login_required
def api_alerts():
    alert_type = request.args.get("type", "all")
    try:
        limit = min(500, max(10, int(request.args.get("limit", 200))))
    except ValueError:
        limit = 200
    rows = database.get_alert_logs(limit=limit, alert_type=alert_type)
    return jsonify({"alerts": rows, "count": len(rows)})


@app.route("/api/health-stats")
@login_required
def api_health_stats():
    try:
        hours = min(168, max(1, int(request.args.get("hours", 24))))
    except ValueError:
        hours = 24
    return jsonify(database.get_scraper_health(hours=hours))


@app.route("/api/webshare")
@login_required
def api_webshare():
    force = request.args.get("refresh") in ("1", "true", "yes")
    return jsonify(product_service.get_webshare_usage_stats(force_refresh=force))


@app.route("/api/apify")
@login_required
def api_apify():
    force = request.args.get("refresh") in ("1", "true", "yes")
    return jsonify(product_service.get_apify_usage_stats(force_refresh=force))


@app.route("/api/settings", methods=["GET", "POST"])
@login_required
def api_settings():
    if request.method == "POST":
        if session.get("role") != "admin":
            return jsonify({"error": "Forbidden: Read-only client cannot modify settings"}), 403
        payload = request.get_json(silent=True) or {}
        if "check_interval" in payload:
            try:
                iv = max(60, int(payload["check_interval"]))
                database.set_setting("check_interval", str(iv))
            except (TypeError, ValueError):
                return jsonify({"error": "Invalid check_interval"}), 400
        if "polling_paused" in payload:
            paused = "1" if str(payload["polling_paused"]).lower() in ("1", "true", "yes") else "0"
            database.set_setting("polling_paused", paused)
        if "free_plan_limit" in payload:
            try:
                fl = max(0, int(payload["free_plan_limit"]))
                database.set_setting("free_plan_limit", str(fl))
            except (TypeError, ValueError):
                return jsonify({"error": "Invalid free_plan_limit"}), 400
        if "apify_check_interval" in payload:
            try:
                aiv = max(900, int(payload["apify_check_interval"]))
                database.set_setting("apify_check_interval", str(aiv))
            except (TypeError, ValueError):
                return jsonify({"error": "Invalid apify_check_interval"}), 400
        if "apify_monthly_budget" in payload:
            try:
                abg = max(0.5, float(payload["apify_monthly_budget"]))
                database.set_setting("apify_monthly_budget", f"{abg:.2f}")
            except (TypeError, ValueError):
                return jsonify({"error": "Invalid apify_monthly_budget"}), 400
        return jsonify({"ok": True, "settings": database.get_all_settings()})

    return jsonify({"settings": database.get_all_settings()})


@app.route("/api/telegram/send", methods=["POST"])
@login_required
@admin_only
def api_telegram_send():
    token = os.getenv("TELEGRAM_BOT_TOKEN") or ""
    if not token:
        return jsonify({"error": "TELEGRAM_BOT_TOKEN is not configured"}), 500
    payload = request.get_json(silent=True) or {}
    mode = str(payload.get("mode") or "single").lower()
    message = str(payload.get("message") or "").strip()
    if not message:
        return jsonify({"error": "Message cannot be empty"}), 400

    if mode == "broadcast":
        targets = database.get_all_active_chat_ids()
        alert_type = "broadcast"
    else:
        try:
            uid = int(payload.get("user_id"))
        except (TypeError, ValueError):
            return jsonify({"error": "Valid user_id is required"}), 400
        targets = [uid]
        alert_type = "direct"

    api_url = f"https://api.telegram.org/bot{token}/sendMessage"
    sent = 0
    failed = 0
    errors = []
    preview = message[:220]

    for cid in targets:
        try:
            r = product_service.requests.post(
                api_url,
                json={"chat_id": cid, "text": message, "parse_mode": "HTML", "disable_web_page_preview": True},
                timeout=12,
            )
            ok = (r.status_code == 200 and (r.json() or {}).get("ok"))
            err = "" if ok else r.text[:200]
            if ok:
                sent += 1
            else:
                failed += 1
                errors.append(f"{cid}: {err}")
            database.log_alert(
                user_id=cid,
                alert_type=alert_type,
                platform="Telegram",
                title="Admin Message",
                message_preview=preview,
                delivery_status="sent" if ok else "failed",
                error_text=err,
            )
        except Exception as exc:
            failed += 1
            errors.append(f"{cid}: {exc}")
            database.log_alert(
                user_id=cid,
                alert_type=alert_type,
                platform="Telegram",
                title="Admin Message",
                message_preview=preview,
                delivery_status="failed",
                error_text=str(exc),
            )

    return jsonify({"ok": True, "sent": sent, "failed": failed, "errors": errors[:10]})


@app.route("/api/export/csv")
@login_required
def api_export_csv():
    rows = database.get_all_tracked_products_admin(status="all")
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "ID", "User ID", "Username", "Platform", "Item ID", "Title", "Live Price", "Lowest Price",
        "Target Price", "Currency", "In Stock", "PIN Codes", "Sellers Count", "Offers Count",
        "Active", "Triggered At", "Created At", "URL",
    ])
    for r in rows:
        writer.writerow([
            r["id"], r["user_id"], r.get("username", ""), r["platform"], r["item_id"], r["title"],
            r["current_price"], r.get("lowest_price"), r["target_price"], r["currency"],
            "Yes" if r["is_in_stock"] else "No", r["pincode"],
            len(r.get("sellers") or []), len(r.get("offers") or []),
            "Yes" if r["is_active"] else "No", r.get("triggered_at") or "", r.get("created_at") or "", r["url"],
        ])
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=stockmighty_tracked_products.csv"},
    )


def start_admin_server(host: str = "0.0.0.0", port: int | None = None) -> threading.Thread | None:
    """Start the Flask admin server in a background daemon thread (called by bot.py)."""
    if os.getenv("ENABLE_ADMIN_WEB", "1").strip() in ("0", "false", "False", "no"):
        logger.info("Admin Web Dashboard disabled via ENABLE_ADMIN_WEB.")
        return None
    target_port = int(port or os.getenv("PORT") or 8080)
    database.init_db()

    def _run():
        try:
            from werkzeug.serving import make_server
            srv = make_server(host, target_port, app, threaded=True)
            logger.info(f"StockMighty Admin Dashboard listening on http://{host}:{target_port}")
            srv.serve_forever()
        except Exception as exc:
            logger.error(f"Admin Web Dashboard failed on {host}:{target_port}: {exc}")

    t = threading.Thread(target=_run, daemon=True, name="AdminWebServer")
    t.start()
    return t


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    database.init_db()
    port = int(os.getenv("PORT") or 8080)
    print(f"StockMighty Admin Dashboard running on http://127.0.0.1:{port} (user: {ADMIN_USERNAME} | client: {CLIENT_USERNAME})")
    app.run(host="0.0.0.0", port=port, debug=False)
