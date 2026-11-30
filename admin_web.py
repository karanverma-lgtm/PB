"""Admin Web Dashboard for StockMighty Bot (@Stockmightybot).

Runs alongside bot.py inside the same Railway container (sharing SQLite WAL alerts.db)
or standalone via `python admin_web.py`.

Environment variables:
- PORT              (set automatically by Railway; default 8080)
- ADMIN_USERNAME    (default: "admin")
- ADMIN_PASSWORD    (recommended to set in Railway Variables; default: "stockmighty123")
- ADMIN_SECRET_KEY  (optional Flask session secret; auto-derived if unset)
- ENABLE_ADMIN_WEB  (default: "1"; set to "0" to disable)
"""

from __future__ import annotations

import os
import io
import csv
import hmac
import hashlib
import logging
import threading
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

load_dotenv()
logger = logging.getLogger("AdminWeb")

ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin").strip()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "stockmighty123").strip()
USING_DEFAULT_PASSWORD = (os.getenv("ADMIN_PASSWORD") is None)
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", 900))

app = Flask(__name__)
_secret_seed = os.getenv("ADMIN_SECRET_KEY") or f"{ADMIN_USERNAME}:{ADMIN_PASSWORD}:{os.getenv('TELEGRAM_BOT_TOKEN', 'dev')}"
app.secret_key = hashlib.sha256(_secret_seed.encode("utf-8")).hexdigest()


def login_required(fn):
    @wraps(fn)
    def _wrapped(*args, **kwargs):
        if not session.get("admin_logged_in"):
            if request.path.startswith("/api/"):
                return jsonify({"error": "Unauthorized"}), 401
            return redirect(url_for("login_page"))
        return fn(*args, **kwargs)
    return _wrapped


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
      <div class="w-10 h-10 rounded-xl bg-blue-600 flex items-center justify-center font-bold text-lg">S</div>
      <div>
        <h1 class="text-xl font-bold text-white">StockMighty Admin</h1>
        <p class="text-xs text-slate-400">@Stockmightybot Control Center</p>
      </div>
    </div>
    {% if error %}
      <div class="mb-4 p-3 rounded-lg bg-rose-950/60 border border-rose-700 text-rose-200 text-sm">{{ error }}</div>
    {% endif %}
    <form method="POST" class="space-y-4">
      <div>
        <label class="block text-xs font-medium text-slate-400 mb-1">Username</label>
        <input name="username" required autofocus class="w-full px-3.5 py-2.5 rounded-lg bg-slate-950 border border-slate-700 text-white focus:outline-none focus:border-blue-500" placeholder="admin" />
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
  <title>StockMighty Admin Dashboard</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
</head>
<body class="bg-slate-950 text-slate-100 min-h-screen">
  <!-- Top Navbar -->
  <header class="border-b border-slate-800 bg-slate-900/80 backdrop-blur sticky top-0 z-20">
    <div class="max-w-7xl mx-auto px-4 sm:px-6 py-3.5 flex flex-wrap items-center justify-between gap-3">
      <div class="flex items-center gap-3">
        <div class="w-9 h-9 rounded-xl bg-gradient-to-br from-blue-500 to-cyan-400 flex items-center justify-center font-bold text-slate-950">S</div>
        <div>
          <h1 class="text-lg font-bold text-white leading-tight">StockMighty Admin</h1>
          <p class="text-xs text-slate-400">@Stockmightybot • Polling every {{ interval_min }} min</p>
        </div>
      </div>
      <div class="flex items-center gap-2.5">
        <button onclick="refreshAll()" class="px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 border border-slate-700 text-xs font-medium text-slate-200 transition">Refresh</button>
        <a href="/api/export/csv" class="px-3 py-1.5 rounded-lg bg-emerald-600/20 hover:bg-emerald-600/30 border border-emerald-500/40 text-xs font-medium text-emerald-300 transition">Export CSV</a>
        <a href="/logout" class="px-3 py-1.5 rounded-lg bg-rose-600/20 hover:bg-rose-600/30 border border-rose-500/40 text-xs font-medium text-rose-300 transition">Logout</a>
      </div>
    </div>
  </header>

  <main class="max-w-7xl mx-auto px-4 sm:px-6 py-6 space-y-6">
    {% if using_default_pw %}
    <div class="p-3.5 rounded-xl bg-amber-950/50 border border-amber-600/50 text-amber-200 text-xs flex items-center justify-between">
      <span><strong>Security Notice:</strong> Using default password. Set <code class="bg-slate-900 px-1.5 py-0.5 rounded">ADMIN_PASSWORD</code> in Railway Variables for production.</span>
    </div>
    {% endif %}

    <!-- KPI Cards -->
    <section class="grid grid-cols-2 md:grid-cols-5 gap-4" id="kpi-grid">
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
        <p class="text-xs text-slate-400">Alerts Triggered</p>
        <p id="stat-triggered" class="text-2xl font-bold text-purple-400 mt-1">—</p>
      </div>
      <div class="bg-slate-900 border border-slate-800 rounded-2xl p-4 col-span-2 md:col-span-1">
        <p class="text-xs text-slate-400">Potential Savings</p>
        <p id="stat-savings" class="text-2xl font-bold text-cyan-400 mt-1">—</p>
      </div>
    </section>

    <!-- Charts Row -->
    <section class="grid grid-cols-1 lg:grid-cols-2 gap-5">
      <div class="bg-slate-900 border border-slate-800 rounded-2xl p-5">
        <h2 class="text-sm font-semibold text-slate-200 mb-3">Products by Platform</h2>
        <div class="h-60"><canvas id="platformChart"></canvas></div>
      </div>
      <div class="bg-slate-900 border border-slate-800 rounded-2xl p-5">
        <h2 class="text-sm font-semibold text-slate-200 mb-3">Top Tracked Delivery PIN Codes</h2>
        <div class="h-60"><canvas id="pinChart"></canvas></div>
      </div>
    </section>

    <!-- Tabs -->
    <div class="flex items-center gap-2 border-b border-slate-800 pb-2">
      <button id="tab-products" onclick="switchTab('products')" class="px-4 py-2 rounded-lg text-sm font-semibold bg-blue-600 text-white">All Tracked Products</button>
      <button id="tab-users" onclick="switchTab('users')" class="px-4 py-2 rounded-lg text-sm font-semibold bg-slate-900 text-slate-400 hover:text-white">Users Summary</button>
      <button id="tab-alerts" onclick="switchTab('alerts')" class="px-4 py-2 rounded-lg text-sm font-semibold bg-slate-900 text-slate-400 hover:text-white">Recent Triggered Alerts</button>
    </div>

    <!-- Products Panel -->
    <section id="panel-products" class="space-y-4">
      <div class="flex flex-wrap items-center gap-3 bg-slate-900 border border-slate-800 rounded-xl p-3.5">
        <input id="filter-search" oninput="loadProducts()" placeholder="Search title, ASIN, PIN, or User ID..." class="flex-1 min-w-[200px] px-3 py-2 rounded-lg bg-slate-950 border border-slate-700 text-sm text-white focus:outline-none focus:border-blue-500" />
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
        </select>
        <span id="user-filter-chip" class="hidden px-2.5 py-1 rounded-lg bg-blue-600/20 border border-blue-500/40 text-xs text-blue-300 flex items-center gap-2">
          User: <strong id="user-filter-val"></strong>
          <button onclick="clearUserFilter()" class="text-rose-300 hover:text-white">&times;</button>
        </span>
      </div>

      <div class="bg-slate-900 border border-slate-800 rounded-2xl overflow-x-auto">
        <table class="w-full text-left text-sm">
          <thead class="bg-slate-800/70 text-xs uppercase text-slate-400">
            <tr>
              <th class="px-4 py-3">ID / User</th>
              <th class="px-4 py-3">Platform & Product</th>
              <th class="px-4 py-3">Prices (Live / Target)</th>
              <th class="px-4 py-3">PIN Codes & Stock</th>
              <th class="px-4 py-3">Offers</th>
              <th class="px-4 py-3">Status</th>
              <th class="px-4 py-3 text-right">Actions</th>
            </tr>
          </thead>
          <tbody id="products-tbody" class="divide-y divide-slate-800 text-slate-200"></tbody>
        </table>
      </div>
    </section>

    <!-- Users Panel -->
    <section id="panel-users" class="hidden">
      <div class="bg-slate-900 border border-slate-800 rounded-2xl overflow-x-auto">
        <table class="w-full text-left text-sm">
          <thead class="bg-slate-800/70 text-xs uppercase text-slate-400">
            <tr>
              <th class="px-4 py-3">Telegram User ID</th>
              <th class="px-4 py-3">Default PIN</th>
              <th class="px-4 py-3">Active Items</th>
              <th class="px-4 py-3">Total Tracked</th>
              <th class="px-4 py-3">Alerts Triggered</th>
              <th class="px-4 py-3">Last Tracked</th>
              <th class="px-4 py-3 text-right">View</th>
            </tr>
          </thead>
          <tbody id="users-tbody" class="divide-y divide-slate-800 text-slate-200"></tbody>
        </table>
      </div>
    </section>

    <!-- Recent Alerts Panel -->
    <section id="panel-alerts" class="hidden">
      <div class="bg-slate-900 border border-slate-800 rounded-2xl overflow-x-auto">
        <table class="w-full text-left text-sm">
          <thead class="bg-slate-800/70 text-xs uppercase text-slate-400">
            <tr>
              <th class="px-4 py-3">Triggered At</th>
              <th class="px-4 py-3">User ID</th>
              <th class="px-4 py-3">Platform</th>
              <th class="px-4 py-3">Product</th>
              <th class="px-4 py-3">Drop Price / Target</th>
            </tr>
          </thead>
          <tbody id="alerts-tbody" class="divide-y divide-slate-800 text-slate-200"></tbody>
        </table>
      </div>
    </section>
  </main>

  <script>
    let selectedUserId = null;
    let platformChart = null;
    let pinChart = null;

    function esc(s) {
      return String(s ?? '').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
    }

    function fmtInr(v, curr='₹') {
      const n = Number(v || 0);
      if (n >= 999999990) return 'Restock Only';
      return curr + n.toLocaleString('en-IN', {maximumFractionDigits: 2});
    }

    function switchTab(name) {
      ['products', 'users', 'alerts'].forEach(t => {
        document.getElementById('panel-' + t).classList.toggle('hidden', t !== name);
        const btn = document.getElementById('tab-' + t);
        btn.className = t === name
          ? 'px-4 py-2 rounded-lg text-sm font-semibold bg-blue-600 text-white'
          : 'px-4 py-2 rounded-lg text-sm font-semibold bg-slate-900 text-slate-400 hover:text-white';
      });
    }

    function filterByUser(uid) {
      selectedUserId = uid;
      document.getElementById('user-filter-val').textContent = uid;
      document.getElementById('user-filter-chip').classList.remove('hidden');
      switchTab('products');
      loadProducts();
    }

    function clearUserFilter() {
      selectedUserId = null;
      document.getElementById('user-filter-chip').classList.add('hidden');
      loadProducts();
    }

    async function loadStats() {
      const res = await fetch('/api/stats');
      const d = await res.json();
      document.getElementById('stat-users').textContent = d.total_users;
      document.getElementById('stat-active').textContent = d.active_items + ' / ' + d.total_items;
      document.getElementById('stat-stock').textContent = d.in_stock_active + ' / ' + d.oos_active;
      document.getElementById('stat-triggered').textContent = d.triggered_items;
      document.getElementById('stat-savings').textContent = '₹' + Number(d.potential_savings || 0).toLocaleString('en-IN', {maximumFractionDigits: 0});

      // Platform chart
      const pLabels = (d.platforms || []).map(x => x.platform);
      const pActive = (d.platforms || []).map(x => x.active);
      if (platformChart) platformChart.destroy();
      platformChart = new Chart(document.getElementById('platformChart'), {
        type: 'doughnut',
        data: {
          labels: pLabels.length ? pLabels : ['No Data'],
          datasets: [{ data: pActive.length ? pActive : [1], backgroundColor: ['#3b82f6','#06b6d4','#10b981','#f59e0b','#a855f7','#f43f5e','#64748b'] }]
        },
        options: { responsive: true, maintainAspectRatio: false, plugins: { legend: { position: 'right', labels: { color: '#cbd5e1' } } } }
      });

      // PIN chart
      const pinLabels = (d.top_pincodes || []).map(x => x.pincode);
      const pinCounts = (d.top_pincodes || []).map(x => x.count);
      if (pinChart) pinChart.destroy();
      pinChart = new Chart(document.getElementById('pinChart'), {
        type: 'bar',
        data: {
          labels: pinLabels.length ? pinLabels : ['None'],
          datasets: [{ label: 'Active Items', data: pinCounts.length ? pinCounts : [0], backgroundColor: '#06b6d4', borderRadius: 6 }]
        },
        options: { responsive: true, maintainAspectRatio: false, plugins: { legend: { display: false } }, scales: { x: { ticks: { color: '#94a3b8' } }, y: { ticks: { color: '#94a3b8', stepSize: 1 } } } }
      });

      // Recent triggers table
      const atbody = document.getElementById('alerts-tbody');
      if (!d.recent_triggers || !d.recent_triggers.length) {
        atbody.innerHTML = '<tr><td colspan="5" class="px-4 py-6 text-center text-slate-500">No triggered alerts yet.</td></tr>';
      } else {
        atbody.innerHTML = d.recent_triggers.map(a => `
          <tr class="hover:bg-slate-800/40">
            <td class="px-4 py-3 text-xs text-slate-400">${esc(a.triggered_at)}</td>
            <td class="px-4 py-3 font-mono text-xs">${esc(a.user_id)}</td>
            <td class="px-4 py-3 text-xs font-semibold text-cyan-400">${esc(a.platform)}</td>
            <td class="px-4 py-3"><a href="${esc(a.url)}" target="_blank" class="text-blue-400 hover:underline">${esc((a.title||'').slice(0, 60))}</a></td>
            <td class="px-4 py-3 font-mono text-xs text-emerald-400">${fmtInr(a.current_price, a.currency)} / ${fmtInr(a.target_price, a.currency)}</td>
          </tr>`).join('');
      }
    }

    async function loadProducts() {
      const status = document.getElementById('filter-status').value;
      const platform = document.getElementById('filter-platform').value;
      const search = document.getElementById('filter-search').value;
      const qs = new URLSearchParams({ status, platform, search });
      if (selectedUserId) qs.set('user_id', selectedUserId);
      const res = await fetch('/api/products?' + qs.toString());
      const items = await res.json();
      const tbody = document.getElementById('products-tbody');
      if (!items.length) {
        tbody.innerHTML = '<tr><td colspan="7" class="px-4 py-8 text-center text-slate-500">No products match this filter.</td></tr>';
        return;
      }
      tbody.innerHTML = items.map(p => {
        const pins = (p.pincodes || []).map(pin => {
          const st = (p.pincode_status || {})[pin];
          const cls = st === true ? 'bg-emerald-950 text-emerald-300 border-emerald-700' : (st === false ? 'bg-rose-950 text-rose-300 border-rose-700' : 'bg-slate-800 text-slate-300 border-slate-700');
          return `<span class="inline-block px-1.5 py-0.5 rounded border text-[11px] font-mono ${cls}">${esc(pin)}</span>`;
        }).join(' ');
        const statusBadge = p.is_active
          ? '<span class="px-2 py-0.5 rounded-full text-xs bg-emerald-500/20 text-emerald-300">Active</span>'
          : (p.triggered_at ? '<span class="px-2 py-0.5 rounded-full text-xs bg-purple-500/20 text-purple-300">Triggered</span>' : '<span class="px-2 py-0.5 rounded-full text-xs bg-slate-700 text-slate-400">Stopped</span>');
        const stockText = p.is_in_stock ? '<span class="text-emerald-400 text-xs">In Stock</span>' : '<span class="text-rose-400 text-xs">Out of Stock</span>';
        const actionBtn = p.is_active
          ? `<button onclick="stopProd(${p.id})" class="px-2.5 py-1 rounded bg-rose-600/20 hover:bg-rose-600/40 text-rose-300 text-xs">Stop</button>`
          : `<button onclick="reactivateProd(${p.id})" class="px-2.5 py-1 rounded bg-emerald-600/20 hover:bg-emerald-600/40 text-emerald-300 text-xs">Resume</button>`;
        return `
          <tr class="hover:bg-slate-800/40">
            <td class="px-4 py-3 align-top">
              <div class="font-mono text-xs text-slate-400">#${p.id}</div>
              <button onclick="filterByUser(${p.user_id})" class="font-mono text-xs text-blue-400 hover:underline">${esc(p.user_id)}</button>
            </td>
            <td class="px-4 py-3 align-top max-w-xs">
              <div class="text-xs font-semibold text-cyan-400">${esc(p.platform)} <span class="text-slate-500 font-mono">(${esc(p.item_id)})</span></div>
              <a href="${esc(p.url)}" target="_blank" class="text-sm text-white hover:text-blue-400 line-clamp-2">${esc((p.title||'').slice(0, 80))}</a>
              <div class="text-[11px] text-slate-500 mt-0.5">Checked: ${esc(p.last_checked_at || 'Pending')}</div>
            </td>
            <td class="px-4 py-3 align-top font-mono text-xs">
              <div class="text-white font-semibold">Live: ${fmtInr(p.current_price, p.currency)}</div>
              <div class="text-cyan-400">Target: ${fmtInr(p.target_price, p.currency)}</div>
              <div class="text-slate-400">Low: ${fmtInr(p.lowest_price || p.current_price, p.currency)}</div>
            </td>
            <td class="px-4 py-3 align-top space-y-1">
              <div>${stockText}</div>
              <div class="flex flex-wrap gap-1">${pins}</div>
            </td>
            <td class="px-4 py-3 align-top text-xs text-amber-300">${(p.offers || []).length} offer(s)</td>
            <td class="px-4 py-3 align-top">${statusBadge}</td>
            <td class="px-4 py-3 align-top text-right space-x-1 whitespace-nowrap">
              <button onclick="editPin(${p.id}, '${esc((p.pincodes||[]).join(','))}')" class="px-2 py-1 rounded bg-slate-800 hover:bg-slate-700 text-slate-300 text-xs">PINs</button>
              ${actionBtn}
            </td>
          </tr>`;
      }).join('');
    }

    async function loadUsers() {
      const res = await fetch('/api/users');
      const users = await res.json();
      const tbody = document.getElementById('users-tbody');
      if (!users.length) {
        tbody.innerHTML = '<tr><td colspan="7" class="px-4 py-8 text-center text-slate-500">No users yet.</td></tr>';
        return;
      }
      tbody.innerHTML = users.map(u => `
        <tr class="hover:bg-slate-800/40">
          <td class="px-4 py-3 font-mono text-sm text-blue-400">${esc(u.user_id)}</td>
          <td class="px-4 py-3 font-mono text-xs">${esc(u.default_pincode)}</td>
          <td class="px-4 py-3 font-semibold text-emerald-400">${u.active_products}</td>
          <td class="px-4 py-3">${u.total_products}</td>
          <td class="px-4 py-3 text-purple-400">${u.triggered_alerts}</td>
          <td class="px-4 py-3 text-xs text-slate-400">${esc(u.last_tracked_at || '—')}</td>
          <td class="px-4 py-3 text-right">
            <button onclick="filterByUser(${u.user_id})" class="px-3 py-1 rounded-lg bg-blue-600/20 hover:bg-blue-600/40 text-blue-300 text-xs">View Products</button>
          </td>
        </tr>`).join('');
    }

    async function stopProd(id) {
      await fetch('/api/products/' + id + '/delete', { method: 'POST' });
      refreshAll();
    }

    async function reactivateProd(id) {
      await fetch('/api/products/' + id + '/reactivate', { method: 'POST' });
      refreshAll();
    }

    async function editPin(id, current) {
      const val = prompt('Enter comma-separated 6-digit PIN code(s) for item #' + id + ':', current);
      if (val === null) return;
      const res = await fetch('/api/products/' + id + '/pincode', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ pincode: val })
      });
      if (!res.ok) alert('Invalid PIN code(s). Use 6-digit Indian PINs.');
      refreshAll();
    }

    function refreshAll() {
      loadStats();
      loadProducts();
      loadUsers();
    }

    refreshAll();
    setInterval(refreshAll, 30000);
  </script>
</body>
</html>"""


@app.route("/health")
def health_check():
    return jsonify({"status": "ok", "service": "stockmighty-admin"})


@app.route("/login", methods=["GET", "POST"])
def login_page():
    error = None
    if request.method == "POST":
        u = (request.form.get("username") or "").strip()
        p = (request.form.get("password") or "").strip()
        if hmac.compare_digest(u, ADMIN_USERNAME) and hmac.compare_digest(p, ADMIN_PASSWORD):
            session["admin_logged_in"] = True
            return redirect(url_for("dashboard"))
        error = "Invalid username or password."
    return render_template_string(LOGIN_HTML, error=error)


@app.route("/logout")
def logout_page():
    session.clear()
    return redirect(url_for("login_page"))


@app.route("/")
@login_required
def dashboard():
    return render_template_string(
        DASHBOARD_HTML,
        interval_min=max(1, CHECK_INTERVAL // 60),
        using_default_pw=USING_DEFAULT_PASSWORD,
    )


@app.route("/api/stats")
@login_required
def api_stats():
    return jsonify(database.get_admin_stats())


@app.route("/api/products")
@login_required
def api_products():
    status = request.args.get("status", "all")
    platform = request.args.get("platform", "all")
    search = request.args.get("search", "")
    uid_raw = request.args.get("user_id")
    uid = int(uid_raw) if (uid_raw and uid_raw.isdigit()) else None
    return jsonify(database.get_all_tracked_products_admin(status=status, platform=platform, search=search, user_id=uid))


@app.route("/api/users")
@login_required
def api_users():
    return jsonify(database.get_all_users_summary())


@app.route("/api/products/<int:product_id>/delete", methods=["POST"])
@login_required
def api_delete_product(product_id: int):
    ok = database.delete_tracked_product(product_id)
    return jsonify({"ok": ok})


@app.route("/api/products/<int:product_id>/reactivate", methods=["POST"])
@login_required
def api_reactivate_product(product_id: int):
    ok = database.reactivate_tracked_product(product_id)
    return jsonify({"ok": ok})


@app.route("/api/products/<int:product_id>/pincode", methods=["POST"])
@login_required
def api_update_pincode(product_id: int):
    payload = request.get_json(silent=True) or {}
    pins = database.parse_pincodes(payload.get("pincode"))
    if not pins:
        return jsonify({"ok": False, "error": "No valid 6-digit PIN provided"}), 400
    ok = database.update_product_pincode(product_id, pins)
    return jsonify({"ok": ok, "pincodes": pins})


@app.route("/api/export/csv")
@login_required
def api_export_csv():
    rows = database.get_all_tracked_products_admin(status="all")
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "ID", "User ID", "Platform", "Item ID", "Title", "Current Price", "Target Price",
        "Lowest Price", "Currency", "In Stock", "PIN Codes", "Active", "Created At", "Triggered At", "URL"
    ])
    for r in rows:
        writer.writerow([
            r["id"], r["user_id"], r["platform"], r["item_id"], r["title"],
            r["current_price"], r["target_price"], r.get("lowest_price"), r["currency"],
            "Yes" if r.get("is_in_stock") else "No", ",".join(r.get("pincodes") or []),
            "Active" if r.get("is_active") else "Inactive", r.get("created_at"), r.get("triggered_at"), r["url"]
        ])
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=stockmighty_tracked_products.csv"},
    )


def start_admin_server() -> Optional[threading.Thread]:
    """Start Flask Admin Webapp in a background daemon thread on 0.0.0.0:$PORT."""
    if os.getenv("ENABLE_ADMIN_WEB", "1").strip() == "0":
        return None
    port = int(os.getenv("PORT", "8080"))

    def _run():
        try:
            # Silence verbose werkzeug request logs
            logging.getLogger("werkzeug").setLevel(logging.WARNING)
            app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False, threaded=True)
        except Exception as e:
            logger.error(f"Admin Webapp failed to start on port {port}: {e}")

    t = threading.Thread(target=_run, name="AdminWebThread", daemon=True)
    t.start()
    logger.info(f"🌐 Admin Webapp live on http://0.0.0.0:{port} (login: /login)")
    return t


if __name__ == "__main__":
    database.init_db()
    port = int(os.getenv("PORT", "8080"))
    print(f"🌐 StockMighty Admin Webapp running at http://localhost:{port}")
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
