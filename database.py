"""Database management module for Multi-Platform Price Drop Tracker.

Supports:
- Persistent SQLite storage with Write-Ahead Logging (WAL) for high concurrency
- Configurable DB path via DATABASE_PATH or DATA_DIR env variables (for Railway Volumes)
- Pending product caching for persistent interactive 1-click button clicks
- Full CRUD operations and automated schema migrations
"""

import sqlite3
import os
import json
from typing import List, Dict, Any, Optional

# Configurable DB path for cloud deployment persistence (e.g. Railway Volume mounted at /data)
DATA_DIR = os.getenv("DATA_DIR")
if DATA_DIR:
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
    except Exception:
        pass
    DB_FILE = os.path.join(DATA_DIR, "alerts.db")
elif os.getenv("DATABASE_PATH"):
    DB_FILE = os.getenv("DATABASE_PATH")
else:
    DB_FILE = os.path.join(os.path.dirname(__file__), "alerts.db")

DEFAULT_PINCODE = os.getenv("DEFAULT_PINCODE", "110001")


def get_db_connection() -> sqlite3.Connection:
    """Return a database connection with dictionary-like row factory and WAL mode."""
    conn = sqlite3.connect(DB_FILE, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA wal_autocheckpoint=1000;")
    return conn


def init_db() -> None:
    """Initialize SQLite tables for tracked products and pending sessions."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS tracked_products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                platform TEXT DEFAULT 'Amazon',
                asin TEXT NOT NULL,
                title TEXT NOT NULL,
                url TEXT NOT NULL,
                image_url TEXT,
                target_price REAL NOT NULL,
                initial_price REAL NOT NULL,
                current_price REAL NOT NULL,
                lowest_price REAL DEFAULT NULL,
                currency TEXT DEFAULT '₹',
                pincode TEXT DEFAULT '110001',
                is_in_stock INTEGER DEFAULT 1,
                offers TEXT DEFAULT '[]',
                pincode_status TEXT DEFAULT '{}',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_checked_at TIMESTAMP NULL,
                is_active INTEGER DEFAULT 1,
                triggered_at TIMESTAMP NULL
            )
            """
        )

        # User preferences and delivery pincode settings
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS user_settings (
                user_id INTEGER PRIMARY KEY,
                pincode TEXT DEFAULT '110001',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        # Temporary table to persist 1-click discount button clicks across bot restarts
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS pending_products (
                item_id TEXT PRIMARY KEY,
                platform TEXT NOT NULL,
                platform_badge TEXT,
                title TEXT NOT NULL,
                price REAL NOT NULL,
                currency TEXT DEFAULT '₹',
                url TEXT NOT NULL,
                image_url TEXT,
                is_in_stock INTEGER DEFAULT 1,
                offers TEXT DEFAULT '[]',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        # Check existing columns and migrate if needed
        cursor.execute("PRAGMA table_info(tracked_products)")
        columns = [row["name"] for row in cursor.fetchall()]

        if "platform" not in columns:
            try:
                cursor.execute("ALTER TABLE tracked_products ADD COLUMN platform TEXT DEFAULT 'Amazon'")
            except Exception:
                pass

        if "pincode" not in columns:
            try:
                cursor.execute("ALTER TABLE tracked_products ADD COLUMN pincode TEXT DEFAULT '110001'")
            except Exception:
                pass

        if "lowest_price" not in columns:
            try:
                cursor.execute("ALTER TABLE tracked_products ADD COLUMN lowest_price REAL DEFAULT NULL")
            except Exception:
                pass

        if "is_in_stock" not in columns:
            try:
                cursor.execute("ALTER TABLE tracked_products ADD COLUMN is_in_stock INTEGER DEFAULT 1")
            except Exception:
                pass

        if "offers" not in columns:
            try:
                cursor.execute("ALTER TABLE tracked_products ADD COLUMN offers TEXT DEFAULT '[]'")
            except Exception:
                pass

        if "pincode_status" not in columns:
            try:
                cursor.execute("ALTER TABLE tracked_products ADD COLUMN pincode_status TEXT DEFAULT '{}'")
            except Exception:
                pass

        cursor.execute("PRAGMA table_info(pending_products)")
        pending_columns = [row["name"] for row in cursor.fetchall()]
        if "is_in_stock" not in pending_columns:
            try:
                cursor.execute("ALTER TABLE pending_products ADD COLUMN is_in_stock INTEGER DEFAULT 1")
            except Exception:
                pass

        if "offers" not in pending_columns:
            try:
                cursor.execute("ALTER TABLE pending_products ADD COLUMN offers TEXT DEFAULT '[]'")
            except Exception:
                pass

        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_products_active ON tracked_products (is_active)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_products_user ON tracked_products (user_id, is_active)"
        )
        # Prune stale pending button sessions older than 7 days
        cursor.execute("DELETE FROM pending_products WHERE updated_at < datetime('now', '-7 days')")
        conn.commit()


def save_pending_product(product: Dict[str, Any]) -> None:
    """Save detected product to pending table so button clicks survive bot restarts."""
    if not product or not product.get("item_id"):
        return
    try:
        is_in_stock = 1 if product.get("in_stock", True) else 0
        offers_json = json.dumps(product.get("offers") or [], ensure_ascii=False)
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO pending_products (
                    item_id, platform, platform_badge, title, price, currency, url, image_url, is_in_stock, offers, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(item_id) DO UPDATE SET
                    platform = excluded.platform,
                    platform_badge = excluded.platform_badge,
                    title = excluded.title,
                    price = excluded.price,
                    currency = excluded.currency,
                    url = excluded.url,
                    image_url = excluded.image_url,
                    is_in_stock = excluded.is_in_stock,
                    offers = excluded.offers,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    product["item_id"],
                    product.get("platform", "Unknown"),
                    product.get("platform_badge", "📦"),
                    product["title"],
                    product.get("price") or 0.0,
                    product.get("currency", "₹"),
                    product["url"],
                    product.get("image_url"),
                    is_in_stock,
                    offers_json,
                ),
            )
            conn.commit()
    except Exception:
        pass


def get_pending_product(item_id: str) -> Optional[Dict[str, Any]]:
    """Retrieve pending product data for button clicks after restart."""
    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT item_id, platform, platform_badge, title, price, currency, url, image_url,
                       COALESCE(is_in_stock, 1) AS is_in_stock,
                       COALESCE(offers, '[]') AS offers
                FROM pending_products
                WHERE item_id = ?
                """,
                (item_id,),
            )
            row = cursor.fetchone()
            if row:
                res = dict(row)
                res["in_stock"] = bool(res.get("is_in_stock", 1))
                try:
                    parsed_offers = json.loads(res.get("offers") or "[]")
                    res["offers"] = parsed_offers if isinstance(parsed_offers, list) else []
                except Exception:
                    res["offers"] = []
                return res
            return None
    except Exception:
        return None


def set_user_pincode(user_id: int, pincode: str) -> None:
    """Set or update user's preferred delivery pincode."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO user_settings (user_id, pincode, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(user_id) DO UPDATE SET
                pincode = excluded.pincode,
                updated_at = CURRENT_TIMESTAMP
            """,
            (user_id, str(pincode).strip()),
        )
        conn.commit()


def get_user_pincode(user_id: int) -> str:
    """Get user's configured delivery pincode or fallback to default."""
    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT pincode FROM user_settings WHERE user_id = ?",
                (user_id,),
            )
            row = cursor.fetchone()
            if row and row["pincode"]:
                return str(row["pincode"]).strip()
    except Exception:
        pass
    return DEFAULT_PINCODE


def add_tracked_product(
    user_id: int,
    chat_id: int,
    platform: str,
    item_id: str,
    title: str,
    url: str,
    image_url: Optional[str],
    target_price: float,
    current_price: float,
    currency: str = "₹",
    pincode: Optional[str] = None,
    is_in_stock: bool = True,
    offers: Optional[Any] = None,
) -> int:
    """Add a new product price drop alert or update target price if already actively tracked."""
    pin = pincode or get_user_pincode(user_id)
    stock_val = 1 if is_in_stock else 0
    offers_json = (
        json.dumps(offers or [], ensure_ascii=False)
        if isinstance(offers, (list, tuple))
        else (str(offers) if offers else "[]")
    )
    with get_db_connection() as conn:
        cursor = conn.cursor()
        # Prevent duplicate active trackers for the same user and product
        cursor.execute(
            """
            SELECT id FROM tracked_products
            WHERE user_id = ? AND platform = ? AND asin = ? AND is_active = 1
            LIMIT 1
            """,
            (user_id, platform, item_id),
        )
        existing = cursor.fetchone()
        if existing:
            product_id = existing["id"]
            cursor.execute(
                """
                UPDATE tracked_products
                SET target_price = ?, current_price = ?, url = ?, image_url = ?, currency = ?, pincode = ?, is_in_stock = ?, offers = ?
                WHERE id = ?
                """,
                (target_price, current_price, url, image_url, currency, pin, stock_val, offers_json, product_id),
            )
            conn.commit()
            return product_id

        cursor.execute(
            """
            INSERT INTO tracked_products (
                user_id, chat_id, platform, asin, title, url, image_url,
                target_price, initial_price, current_price, lowest_price, currency, pincode, is_in_stock, offers, is_active
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
            """,
            (
                user_id,
                chat_id,
                platform,
                item_id,
                title,
                url,
                image_url,
                target_price,
                current_price,
                current_price,
                current_price,
                currency,
                pin,
                stock_val,
                offers_json,
            ),
        )
        conn.commit()
        return cursor.lastrowid


def parse_pincodes(raw: Any) -> List[str]:
    """Parse single or comma/space-separated 6-digit pincodes into a deduplicated ordered list."""
    if not raw:
        return []
    if isinstance(raw, (list, tuple)):
        tokens = [str(x).strip() for x in raw]
    else:
        tokens = [t.strip() for t in str(raw).replace(";", ",").replace(" ", ",").split(",")]
    seen = set()
    result: List[str] = []
    for tok in tokens:
        if tok.isdigit() and len(tok) == 6 and tok not in seen:
            seen.add(tok)
            result.append(tok)
    return result


def format_pincodes(pins: Any) -> str:
    """Normalize a list or string of pincodes into comma-separated storage format."""
    parsed = parse_pincodes(pins)
    return ",".join(parsed) if parsed else DEFAULT_PINCODE


def _decode_product_row(row: sqlite3.Row) -> Dict[str, Any]:
    """Decode JSON fields (offers, pincode_status) and parsed pincodes list on a product row."""
    r = dict(row)
    try:
        parsed_offers = json.loads(r.get("offers") or "[]")
        r["offers"] = parsed_offers if isinstance(parsed_offers, list) else []
    except Exception:
        r["offers"] = []
    try:
        parsed_status = json.loads(r.get("pincode_status") or "{}")
        r["pincode_status"] = parsed_status if isinstance(parsed_status, dict) else {}
    except Exception:
        r["pincode_status"] = {}
    r["pincodes"] = parse_pincodes(r.get("pincode")) or [DEFAULT_PINCODE]
    return r


def get_product_by_id(product_id: int, user_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """Retrieve a single active tracked product by ID."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        if user_id is not None:
            cursor.execute(
                """
                SELECT id, user_id, chat_id, platform, asin AS item_id, title, url, image_url,
                       target_price, initial_price, current_price, lowest_price, currency, pincode,
                       COALESCE(is_in_stock, 1) AS is_in_stock,
                       COALESCE(offers, '[]') AS offers,
                       COALESCE(pincode_status, '{}') AS pincode_status,
                       created_at
                FROM tracked_products
                WHERE id = ? AND user_id = ? AND is_active = 1
                LIMIT 1
                """,
                (product_id, user_id),
            )
        else:
            cursor.execute(
                """
                SELECT id, user_id, chat_id, platform, asin AS item_id, title, url, image_url,
                       target_price, initial_price, current_price, lowest_price, currency, pincode,
                       COALESCE(is_in_stock, 1) AS is_in_stock,
                       COALESCE(offers, '[]') AS offers,
                       COALESCE(pincode_status, '{}') AS pincode_status,
                       created_at
                FROM tracked_products
                WHERE id = ? AND is_active = 1
                LIMIT 1
                """,
                (product_id,),
            )
        row = cursor.fetchone()
        return _decode_product_row(row) if row else None


def get_user_products(user_id: int) -> List[Dict[str, Any]]:
    """Retrieve all active tracked products for a specific user."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, user_id, chat_id, platform, asin AS item_id, title, url, image_url,
                   target_price, initial_price, current_price, lowest_price, currency, pincode,
                   COALESCE(is_in_stock, 1) AS is_in_stock,
                   COALESCE(offers, '[]') AS offers,
                   COALESCE(pincode_status, '{}') AS pincode_status,
                   created_at
            FROM tracked_products
            WHERE user_id = ? AND is_active = 1
            ORDER BY created_at DESC
            """,
            (user_id,),
        )
        return [_decode_product_row(row) for row in cursor.fetchall()]


def get_all_active_products() -> List[Dict[str, Any]]:
    """Retrieve all active tracked products across all users for background checking."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, user_id, chat_id, platform, asin AS item_id, title, url, image_url,
                   target_price, initial_price, current_price, lowest_price, currency, pincode,
                   COALESCE(is_in_stock, 1) AS is_in_stock,
                   COALESCE(offers, '[]') AS offers,
                   COALESCE(pincode_status, '{}') AS pincode_status
            FROM tracked_products
            WHERE is_active = 1
            """
        )
        return [_decode_product_row(row) for row in cursor.fetchall()]


def update_product_offers(product_id: int, offers: Any) -> None:
    """Update tracked product active offers."""
    offers_json = (
        json.dumps(offers or [], ensure_ascii=False)
        if isinstance(offers, (list, tuple))
        else (str(offers) if offers else "[]")
    )
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE tracked_products
            SET offers = ?,
                last_checked_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (offers_json, product_id),
        )
        conn.commit()


def update_product_stock_status(product_id: int, is_in_stock: bool, current_price: Optional[float] = None) -> None:
    """Update stock availability status and optionally new price."""
    stock_val = 1 if is_in_stock else 0
    with get_db_connection() as conn:
        cursor = conn.cursor()
        if is_in_stock and current_price is not None and current_price > 0:
            cursor.execute(
                """
                UPDATE tracked_products
                SET is_in_stock = ?,
                    current_price = ?,
                    lowest_price = MIN(COALESCE(lowest_price, current_price, ?), ?),
                    last_checked_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (stock_val, current_price, current_price, current_price, product_id),
            )
        else:
            cursor.execute(
                """
                UPDATE tracked_products
                SET is_in_stock = ?,
                    last_checked_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (stock_val, product_id),
            )
        conn.commit()


def update_product_price(product_id: int, new_price: float) -> None:
    """Update the latest known price for a tracked product and record all-time lowest price."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE tracked_products
            SET current_price = ?,
                lowest_price = MIN(COALESCE(lowest_price, current_price, ?), ?),
                last_checked_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (new_price, new_price, new_price, product_id),
        )
        conn.commit()


def update_product_pincode(product_id: int, pincode: Any, user_id: Optional[int] = None) -> bool:
    """Update delivery pincode(s) for a specific active tracked product."""
    pin = format_pincodes(pincode)
    with get_db_connection() as conn:
        cursor = conn.cursor()
        if user_id is not None:
            cursor.execute(
                """
                UPDATE tracked_products
                SET pincode = ?, last_checked_at = CURRENT_TIMESTAMP
                WHERE id = ? AND user_id = ? AND is_active = 1
                """,
                (pin, product_id, user_id),
            )
        else:
            cursor.execute(
                """
                UPDATE tracked_products
                SET pincode = ?, last_checked_at = CURRENT_TIMESTAMP
                WHERE id = ? AND is_active = 1
                """,
                (pin, product_id),
            )
        conn.commit()
        return cursor.rowcount > 0


def update_product_pincode_status(product_id: int, pincode_status: Dict[str, bool]) -> None:
    """Persist per-pincode stock availability map for a tracked product."""
    status_json = json.dumps(pincode_status or {}, ensure_ascii=False)
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE tracked_products
            SET pincode_status = ?,
                last_checked_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (status_json, product_id),
        )
        conn.commit()


def mark_product_triggered(product_id: int, drop_price: float) -> None:
    """Mark a product alert as triggered so user is not repeatedly spammed."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE tracked_products
            SET is_active = 0,
                current_price = ?,
                triggered_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (drop_price, product_id),
        )
        conn.commit()


def delete_tracked_product(product_id: int, user_id: Optional[int] = None) -> bool:
    """Delete (deactivate) a tracked product by ID."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        if user_id is not None:
            cursor.execute(
                "UPDATE tracked_products SET is_active = 0 WHERE id = ? AND user_id = ?",
                (product_id, user_id),
            )
        else:
            cursor.execute(
                "UPDATE tracked_products SET is_active = 0 WHERE id = ?",
                (product_id,),
            )
        conn.commit()
        return cursor.rowcount > 0


def clear_user_products(user_id: int) -> int:
    """Clear all active tracked products for a user."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE tracked_products SET is_active = 0 WHERE user_id = ? AND is_active = 1",
            (user_id,),
        )
        conn.commit()
        return cursor.rowcount


# ---------------------------------------------------------
# Admin Dashboard Queries & Analytics
# ---------------------------------------------------------

def reactivate_tracked_product(product_id: int) -> bool:
    """Reactivate a previously stopped or triggered tracked product."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE tracked_products SET is_active = 1, triggered_at = NULL WHERE id = ?",
            (product_id,),
        )
        conn.commit()
        return cursor.rowcount > 0


def get_all_tracked_products_admin(
    status: str = "all",
    platform: str = "all",
    search: str = "",
    user_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Retrieve tracked products across all users with optional filters for the admin dashboard."""
    clauses = []
    params: List[Any] = []

    if status == "active":
        clauses.append("is_active = 1")
    elif status == "triggered":
        clauses.append("triggered_at IS NOT NULL")
    elif status == "inactive":
        clauses.append("is_active = 0")

    if platform and platform.lower() != "all":
        clauses.append("LOWER(platform) = LOWER(?)")
        params.append(platform)

    if user_id is not None:
        clauses.append("user_id = ?")
        params.append(int(user_id))

    if search and search.strip():
        q = f"%{search.strip()}%"
        clauses.append("(title LIKE ? OR asin LIKE ? OR pincode LIKE ? OR CAST(user_id AS TEXT) LIKE ?)")
        params.extend([q, q, q, q])

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"""
            SELECT id, user_id, chat_id, platform, asin AS item_id, title, url, image_url,
                   target_price, initial_price, current_price, lowest_price, currency, pincode,
                   COALESCE(is_in_stock, 1) AS is_in_stock,
                   COALESCE(offers, '[]') AS offers,
                   COALESCE(pincode_status, '{{}}') AS pincode_status,
                   created_at, last_checked_at, is_active, triggered_at
            FROM tracked_products
            {where_sql}
            ORDER BY is_active DESC, created_at DESC
            LIMIT 500
            """,
            params,
        )
        return [_decode_product_row(row) for row in cursor.fetchall()]


def get_all_users_summary() -> List[Dict[str, Any]]:
    """Return per-user tracking summary and default pincode."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT
                tp.user_id,
                COALESCE(us.pincode, '110001') AS default_pincode,
                COUNT(*) AS total_products,
                SUM(CASE WHEN tp.is_active = 1 THEN 1 ELSE 0 END) AS active_products,
                SUM(CASE WHEN tp.triggered_at IS NOT NULL THEN 1 ELSE 0 END) AS triggered_alerts,
                MAX(tp.created_at) AS last_tracked_at
            FROM tracked_products tp
            LEFT JOIN user_settings us ON us.user_id = tp.user_id
            GROUP BY tp.user_id
            ORDER BY active_products DESC, total_products DESC
            """
        )
        return [dict(row) for row in cursor.fetchall()]


def get_admin_stats() -> Dict[str, Any]:
    """Compute high-level analytics for the admin dashboard."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT
                COUNT(*) AS total_items,
                SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END) AS active_items,
                SUM(CASE WHEN triggered_at IS NOT NULL THEN 1 ELSE 0 END) AS triggered_items,
                SUM(CASE WHEN is_active = 1 AND COALESCE(is_in_stock, 1) = 1 THEN 1 ELSE 0 END) AS in_stock_active,
                SUM(CASE WHEN is_active = 1 AND COALESCE(is_in_stock, 1) = 0 THEN 1 ELSE 0 END) AS oos_active,
                COUNT(DISTINCT user_id) AS total_users
            FROM tracked_products
            """
        )
        summary = dict(cursor.fetchone() or {})
        for k in ("total_items", "active_items", "triggered_items", "in_stock_active", "oos_active", "total_users"):
            summary[k] = int(summary.get(k) or 0)

        # Platform breakdown (active vs total)
        cursor.execute(
            """
            SELECT platform,
                   COUNT(*) AS total,
                   SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END) AS active
            FROM tracked_products
            GROUP BY platform
            ORDER BY active DESC, total DESC
            """
        )
        platforms = [dict(r) for r in cursor.fetchall()]

        # Top tracked PIN codes & potential savings across active items
        cursor.execute(
            """
            SELECT pincode, initial_price, target_price, current_price
            FROM tracked_products
            WHERE is_active = 1
            """
        )
        pin_counts: Dict[str, int] = {}
        potential_savings = 0.0
        for r in cursor.fetchall():
            for pin in parse_pincodes(r["pincode"]):
                pin_counts[pin] = pin_counts.get(pin, 0) + 1
            tp = r["target_price"] or 0.0
            cp = r["current_price"] or 0.0
            if 0 < tp < 999999990 and cp > tp:
                potential_savings += (cp - tp)

        top_pincodes = sorted(pin_counts.items(), key=lambda kv: kv[1], reverse=True)[:10]

        # Recent triggered alerts
        cursor.execute(
            """
            SELECT id, user_id, platform, title, current_price, target_price, currency, triggered_at, url
            FROM tracked_products
            WHERE triggered_at IS NOT NULL
            ORDER BY triggered_at DESC
            LIMIT 10
            """
        )
        recent_triggers = [dict(r) for r in cursor.fetchall()]

        return {
            **summary,
            "potential_savings": round(potential_savings, 2),
            "platforms": platforms,
            "top_pincodes": [{"pincode": k, "count": v} for k, v in top_pincodes],
            "recent_triggers": recent_triggers,
            "db_file": DB_FILE,
        }
