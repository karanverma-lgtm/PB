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

        # User preferences, identity, and plan settings
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS user_settings (
                user_id INTEGER PRIMARY KEY,
                pincode TEXT DEFAULT '110001',
                username TEXT DEFAULT '',
                first_name TEXT DEFAULT '',
                plan TEXT DEFAULT 'free',
                max_products INTEGER DEFAULT 0,
                tags TEXT DEFAULT '',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        # Price & stock snapshot history for trend charts
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS price_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                price REAL NOT NULL,
                is_in_stock INTEGER DEFAULT 1,
                recorded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        # Sent / failed alert delivery logs
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS alert_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                product_id INTEGER,
                alert_type TEXT DEFAULT 'info',
                platform TEXT DEFAULT '',
                title TEXT DEFAULT '',
                message_preview TEXT DEFAULT '',
                delivery_status TEXT DEFAULT 'sent',
                error_text TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        # Per-platform scraper telemetry and error logs
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS scraper_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                platform TEXT NOT NULL,
                url TEXT DEFAULT '',
                success INTEGER DEFAULT 1,
                duration_ms INTEGER DEFAULT 0,
                error_message TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        # Runtime settings controlled from the Admin Dashboard
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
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
                sellers TEXT DEFAULT '[]',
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

        if "sellers" not in columns:
            try:
                cursor.execute("ALTER TABLE tracked_products ADD COLUMN sellers TEXT DEFAULT '[]'")
            except Exception:
                pass

        if "best_effective_price" not in columns:
            try:
                cursor.execute("ALTER TABLE tracked_products ADD COLUMN best_effective_price REAL DEFAULT NULL")
            except Exception:
                pass

        cursor.execute("PRAGMA table_info(user_settings)")
        us_columns = [row["name"] for row in cursor.fetchall()]
        for col_name, col_type in (
            ("username", "TEXT DEFAULT ''"),
            ("first_name", "TEXT DEFAULT ''"),
            ("plan", "TEXT DEFAULT 'free'"),
            ("max_products", "INTEGER DEFAULT 0"),
            ("tags", "TEXT DEFAULT ''"),
        ):
            if col_name not in us_columns:
                try:
                    cursor.execute(f"ALTER TABLE user_settings ADD COLUMN {col_name} {col_type}")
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

        if "sellers" not in pending_columns:
            try:
                cursor.execute("ALTER TABLE pending_products ADD COLUMN sellers TEXT DEFAULT '[]'")
            except Exception:
                pass

        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_products_active ON tracked_products (is_active)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_products_user ON tracked_products (user_id, is_active)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_price_history_prod ON price_history (product_id, recorded_at)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_alert_logs_created ON alert_logs (created_at DESC)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_scraper_logs_platform ON scraper_logs (platform, created_at DESC)"
        )

        # Idempotent migration: fix legacy fkrt.co short links misclassified as Savana
        try:
            cursor.execute(
                "UPDATE tracked_products SET platform = 'Flipkart' "
                "WHERE platform = 'Savana' AND LOWER(url) LIKE '%fkrt.co%'"
            )
        except Exception:
            pass

        # Seed default runtime settings if absent
        default_interval = str(os.getenv("CHECK_INTERVAL", "900"))
        for k, v in (
            ("check_interval", default_interval),
            ("polling_paused", "0"),
            ("free_plan_limit", "0"),
            ("apify_check_interval", "21600"),
            ("apify_monthly_budget", "4.50"),
        ):
            cursor.execute(
                "INSERT OR IGNORE INTO app_settings (key, value) VALUES (?, ?)",
                (k, v),
            )

        # One-time migration for quota_v2: auto-upgrade existing >5-item users to VIP & switch default free limit to Unlimited (0)
        cursor.execute("SELECT value FROM app_settings WHERE key = 'quota_v2_migrated' LIMIT 1")
        migrated_row = cursor.fetchone()
        if not migrated_row or str(migrated_row["value"]) != "1":
            cursor.execute(
                """
                SELECT user_id
                FROM tracked_products
                WHERE is_active = 1
                GROUP BY user_id
                HAVING COUNT(*) > 5
                """
            )
            heavy_users = [int(r["user_id"]) for r in cursor.fetchall()]
            for uid in heavy_users:
                cursor.execute(
                    """
                    INSERT INTO user_settings (user_id, pincode, plan, max_products, updated_at)
                    VALUES (?, ?, 'vip', 9999, CURRENT_TIMESTAMP)
                    ON CONFLICT(user_id) DO UPDATE SET
                        plan = 'vip',
                        max_products = CASE WHEN COALESCE(user_settings.max_products, 0) < 9999 THEN 9999 ELSE user_settings.max_products END,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (uid, DEFAULT_PINCODE),
                )
            cursor.execute(
                "UPDATE user_settings SET max_products = 0 WHERE COALESCE(plan, 'free') = 'free' AND max_products = 5"
            )
            cursor.execute(
                "UPDATE app_settings SET value = '0', updated_at = CURRENT_TIMESTAMP WHERE key = 'free_plan_limit' AND value = '5'"
            )
            cursor.execute(
                """
                INSERT INTO app_settings (key, value, updated_at)
                VALUES ('quota_v2_migrated', '1', CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET value = '1', updated_at = CURRENT_TIMESTAMP
                """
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
        sellers_json = json.dumps(product.get("sellers") or [], ensure_ascii=False)
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO pending_products (
                    item_id, platform, platform_badge, title, price, currency, url, image_url, is_in_stock, offers, sellers, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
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
                    sellers = excluded.sellers,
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
                    sellers_json,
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
                       COALESCE(offers, '[]') AS offers,
                       COALESCE(sellers, '[]') AS sellers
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
                try:
                    parsed_sellers = json.loads(res.get("sellers") or "[]")
                    res["sellers"] = parsed_sellers if isinstance(parsed_sellers, list) else []
                except Exception:
                    res["sellers"] = []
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
    sellers: Optional[Any] = None,
) -> int:
    """Add a new product price drop alert or update target price if already actively tracked."""
    pin = format_pincodes(pincode) if pincode else get_user_pincode(user_id)
    stock_val = 1 if is_in_stock else 0
    offers_json = (
        json.dumps(offers or [], ensure_ascii=False)
        if isinstance(offers, (list, tuple))
        else (str(offers) if offers else "[]")
    )
    sellers_json = (
        json.dumps(sellers or [], ensure_ascii=False)
        if isinstance(sellers, (list, tuple))
        else (str(sellers) if sellers else "[]")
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
                SET target_price = ?, current_price = ?, url = ?, image_url = ?, currency = ?, pincode = ?, is_in_stock = ?, offers = ?, sellers = ?
                WHERE id = ?
                """,
                (target_price, current_price, url, image_url, currency, pin, stock_val, offers_json, sellers_json, product_id),
            )
            if current_price and current_price > 0:
                cursor.execute(
                    "INSERT INTO price_history (product_id, price, is_in_stock) VALUES (?, ?, ?)",
                    (product_id, float(current_price), stock_val),
                )
            conn.commit()
            return product_id

        cursor.execute(
            """
            INSERT INTO tracked_products (
                user_id, chat_id, platform, asin, title, url, image_url,
                target_price, initial_price, current_price, lowest_price, currency, pincode, is_in_stock, offers, sellers, is_active
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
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
                sellers_json,
            ),
        )
        new_id = cursor.lastrowid
        if new_id and current_price and current_price > 0:
            cursor.execute(
                "INSERT INTO price_history (product_id, price, is_in_stock) VALUES (?, ?, ?)",
                (new_id, float(current_price), stock_val),
            )
        conn.commit()
        return new_id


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
    """Decode JSON fields (offers, sellers, pincode_status) and parsed pincodes list on a product row."""
    r = dict(row)
    for json_field, fallback in (("offers", []), ("sellers", [])):
        try:
            parsed = json.loads(r.get(json_field) or "[]")
            r[json_field] = parsed if isinstance(parsed, list) else fallback
        except Exception:
            r[json_field] = list(fallback)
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
                       best_effective_price,
                       COALESCE(is_in_stock, 1) AS is_in_stock,
                       COALESCE(offers, '[]') AS offers,
                       COALESCE(sellers, '[]') AS sellers,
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
                       best_effective_price,
                       COALESCE(is_in_stock, 1) AS is_in_stock,
                       COALESCE(offers, '[]') AS offers,
                       COALESCE(sellers, '[]') AS sellers,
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
                   best_effective_price,
                   COALESCE(is_in_stock, 1) AS is_in_stock,
                   COALESCE(offers, '[]') AS offers,
                   COALESCE(sellers, '[]') AS sellers,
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
                   best_effective_price,
                   COALESCE(is_in_stock, 1) AS is_in_stock,
                   COALESCE(offers, '[]') AS offers,
                   COALESCE(sellers, '[]') AS sellers,
                   COALESCE(pincode_status, '{}') AS pincode_status,
                   last_checked_at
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


def update_product_sellers(product_id: int, sellers: Any) -> None:
    """Persist scraped seller & Buy Box comparison list for a tracked product."""
    sellers_json = (
        json.dumps(sellers or [], ensure_ascii=False)
        if isinstance(sellers, (list, tuple))
        else (str(sellers) if sellers else "[]")
    )
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE tracked_products
            SET sellers = ?,
                last_checked_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (sellers_json, product_id),
        )
        conn.commit()


def touch_product_last_checked(product_id: int) -> None:
    """Refresh last_checked_at timestamp when a checked item remains out-of-stock or unchanged."""
    with get_db_connection() as conn:
        conn.execute(
            "UPDATE tracked_products SET last_checked_at = CURRENT_TIMESTAMP WHERE id = ?",
            (product_id,),
        )
        conn.commit()


def update_product_best_effective_price(product_id: int, best_price: float) -> None:
    """Persist latest computed best effective net price (after bank/EMI/coupon offers)."""
    with get_db_connection() as conn:
        conn.execute(
            "UPDATE tracked_products SET best_effective_price = ? WHERE id = ?",
            (float(best_price), product_id),
        )
        conn.commit()


def update_product_target_price(product_id: int, target_price: float, user_id: Optional[int] = None) -> bool:
    """Update target price for a tracked product (works on active or inactive items in admin)."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        if user_id is not None:
            cursor.execute(
                "UPDATE tracked_products SET target_price = ? WHERE id = ? AND user_id = ?",
                (float(target_price), product_id, user_id),
            )
        else:
            cursor.execute(
                "UPDATE tracked_products SET target_price = ? WHERE id = ?",
                (float(target_price), product_id),
            )
        conn.commit()
        return cursor.rowcount > 0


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


def get_product_by_id_admin(product_id: int) -> Optional[Dict[str, Any]]:
    """Retrieve any tracked product by ID (active or inactive) for admin operations."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, user_id, chat_id, platform, asin AS item_id, title, url, image_url,
                   target_price, initial_price, current_price, lowest_price, currency, pincode,
                   best_effective_price,
                   COALESCE(is_in_stock, 1) AS is_in_stock,
                   COALESCE(offers, '[]') AS offers,
                   COALESCE(sellers, '[]') AS sellers,
                   COALESCE(pincode_status, '{}') AS pincode_status,
                   created_at, last_checked_at, is_active, triggered_at
            FROM tracked_products
            WHERE id = ?
            LIMIT 1
            """,
            (product_id,),
        )
        row = cursor.fetchone()
        return _decode_product_row(row) if row else None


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
        clauses.append("tp.is_active = 1")
    elif status == "triggered":
        clauses.append("tp.triggered_at IS NOT NULL")
    elif status == "inactive":
        clauses.append("tp.is_active = 0")

    if platform and platform.lower() != "all":
        clauses.append("LOWER(tp.platform) = LOWER(?)")
        params.append(platform)

    if user_id is not None:
        clauses.append("tp.user_id = ?")
        params.append(int(user_id))

    if search and search.strip():
        q = f"%{search.strip()}%"
        clauses.append(
            "(tp.title LIKE ? OR tp.asin LIKE ? OR tp.pincode LIKE ? OR CAST(tp.user_id AS TEXT) LIKE ? "
            "OR COALESCE(us.username, '') LIKE ? OR COALESCE(us.first_name, '') LIKE ?)"
        )
        params.extend([q, q, q, q, q, q])

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"""
            SELECT tp.id, tp.user_id, tp.chat_id, tp.platform, tp.asin AS item_id, tp.title, tp.url, tp.image_url,
                   tp.target_price, tp.initial_price, tp.current_price, tp.lowest_price, tp.currency, tp.pincode,
                   tp.best_effective_price,
                   COALESCE(tp.is_in_stock, 1) AS is_in_stock,
                   COALESCE(tp.offers, '[]') AS offers,
                   COALESCE(tp.sellers, '[]') AS sellers,
                   COALESCE(tp.pincode_status, '{{}}') AS pincode_status,
                   COALESCE(us.username, '') AS username,
                   COALESCE(us.first_name, '') AS first_name,
                   COALESCE(us.plan, 'free') AS user_plan,
                   tp.created_at, tp.last_checked_at, tp.is_active, tp.triggered_at
            FROM tracked_products tp
            LEFT JOIN user_settings us ON us.user_id = tp.user_id
            {where_sql}
            ORDER BY tp.is_active DESC, tp.created_at DESC
            LIMIT 500
            """,
            params,
        )
        return [_decode_product_row(row) for row in cursor.fetchall()]


def get_all_users_summary() -> List[Dict[str, Any]]:
    """Return per-user tracking summary, profile metadata, tags, and SaaS quota plan."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT
                u.user_id,
                COALESCE(us.pincode, '110001') AS default_pincode,
                COALESCE(us.username, '') AS username,
                COALESCE(us.first_name, '') AS first_name,
                COALESCE(us.plan, 'free') AS plan,
                COALESCE(us.max_products, 0) AS max_products,
                COALESCE(us.tags, '') AS tags,
                COUNT(tp.id) AS total_products,
                SUM(CASE WHEN tp.is_active = 1 THEN 1 ELSE 0 END) AS active_products,
                SUM(CASE WHEN tp.triggered_at IS NOT NULL THEN 1 ELSE 0 END) AS triggered_alerts,
                MAX(COALESCE(tp.created_at, us.updated_at)) AS last_tracked_at
            FROM (
                SELECT user_id FROM tracked_products
                UNION
                SELECT user_id FROM user_settings
            ) u
            LEFT JOIN user_settings us ON us.user_id = u.user_id
            LEFT JOIN tracked_products tp ON tp.user_id = u.user_id
            GROUP BY u.user_id
            ORDER BY active_products DESC, total_products DESC, u.user_id DESC
            """
        )
        rows = []
        for row in cursor.fetchall():
            d = dict(row)
            d["total_products"] = int(d.get("total_products") or 0)
            d["active_products"] = int(d.get("active_products") or 0)
            d["triggered_alerts"] = int(d.get("triggered_alerts") or 0)
            d["max_products"] = int(d.get("max_products") or 0)
            rows.append(d)
        return rows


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

        cursor.execute("SELECT COUNT(*) AS cnt FROM alert_logs")
        alerts_row = cursor.fetchone()
        total_alert_logs = int(alerts_row["cnt"]) if alerts_row else 0

        return {
            **summary,
            "total_alert_logs": total_alert_logs,
            "potential_savings": round(potential_savings, 2),
            "platforms": platforms,
            "top_pincodes": [{"pincode": k, "count": v} for k, v in top_pincodes],
            "recent_triggers": recent_triggers,
            "db_file": DB_FILE,
        }


# ---------------------------------------------------------
# Price History, Alert Logs, Scraper Telemetry & SaaS Settings
# ---------------------------------------------------------

def record_price_history(product_id: int, price: float, is_in_stock: bool = True) -> None:
    """Append a price/stock snapshot to price_history for trend charting."""
    if not product_id or price is None or price <= 0:
        return
    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO price_history (product_id, price, is_in_stock) VALUES (?, ?, ?)",
                (int(product_id), float(price), 1 if is_in_stock else 0),
            )
            conn.commit()
    except Exception:
        pass


def get_price_history(product_id: int, limit: int = 200) -> List[Dict[str, Any]]:
    """Return chronological price history snapshots for a tracked product."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, product_id, price, is_in_stock, recorded_at
            FROM (
                SELECT id, product_id, price, is_in_stock, recorded_at
                FROM price_history
                WHERE product_id = ?
                ORDER BY recorded_at DESC, id DESC
                LIMIT ?
            ) sub
            ORDER BY recorded_at ASC, id ASC
            """,
            (int(product_id), int(limit)),
        )
        return [dict(r) for r in cursor.fetchall()]


def log_alert(
    user_id: int,
    product_id: Optional[int] = None,
    alert_type: str = "info",
    platform: str = "",
    title: str = "",
    message_preview: str = "",
    delivery_status: str = "sent",
    error_text: str = "",
) -> None:
    """Record a notification delivery attempt in alert_logs."""
    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO alert_logs (
                    user_id, product_id, alert_type, platform, title, message_preview, delivery_status, error_text
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(user_id),
                    int(product_id) if product_id is not None else None,
                    str(alert_type or "info")[:40],
                    str(platform or "")[:40],
                    str(title or "")[:200],
                    str(message_preview or "")[:300],
                    str(delivery_status or "sent")[:20],
                    str(error_text or "")[:300],
                ),
            )
            conn.commit()
    except Exception:
        pass


def has_recent_alert(product_id: int, alert_type: str, hours: int = 6) -> bool:
    """Return True if a sent alert of `alert_type` was already logged for `product_id` within `hours` hours."""
    if not product_id or hours <= 0 or not alert_type:
        return False
    try:
        window = f"-{int(hours)} hours"
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT 1
                FROM alert_logs
                WHERE product_id = ?
                  AND alert_type = ?
                  AND delivery_status = 'sent'
                  AND created_at >= datetime('now', ?)
                LIMIT 1
                """,
                (int(product_id), str(alert_type), window),
            )
            return cursor.fetchone() is not None
    except Exception:
        return False


def has_recent_offer_alert(product_id: int, hours: int = 24) -> bool:
    """Return True if an offer_change alert was already sent for this product within the last `hours` hours."""
    return has_recent_alert(product_id, "offer_change", hours=hours)


def get_alert_logs(limit: int = 200, alert_type: str = "all") -> List[Dict[str, Any]]:
    """Retrieve recent alert delivery logs joined with user profile info."""
    clauses = []
    params: List[Any] = []
    if alert_type and alert_type.lower() != "all":
        clauses.append("LOWER(al.alert_type) = LOWER(?)")
        params.append(alert_type)
    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(int(limit))
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"""
            SELECT al.id, al.user_id, al.product_id, al.alert_type, al.platform, al.title,
                   al.message_preview, al.delivery_status, al.error_text, al.created_at,
                   COALESCE(us.username, '') AS username,
                   COALESCE(us.first_name, '') AS first_name
            FROM alert_logs al
            LEFT JOIN user_settings us ON us.user_id = al.user_id
            {where_sql}
            ORDER BY al.created_at DESC, al.id DESC
            LIMIT ?
            """,
            params,
        )
        return [dict(r) for r in cursor.fetchall()]


def log_scrape_event(
    platform: str,
    url: str = "",
    success: bool = True,
    duration_ms: int = 0,
    error_message: str = "",
) -> None:
    """Record a single scraper attempt outcome and latency for health analytics."""
    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO scraper_logs (platform, url, success, duration_ms, error_message)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    str(platform or "Unknown")[:40],
                    str(url or "")[:300],
                    1 if success else 0,
                    int(duration_ms or 0),
                    str(error_message or "")[:300],
                ),
            )
            # Keep table bounded to last 50,000 events (~7 days of 15-min cycles)
            cursor.execute(
                "DELETE FROM scraper_logs WHERE id < (SELECT MAX(id) - 50000 FROM scraper_logs)"
            )
            conn.commit()
    except Exception:
        pass


def get_scraper_health(hours: int = 24) -> Dict[str, Any]:
    """Aggregate per-platform scraper success rates, avg latency, and recent errors."""
    window = f"-{int(hours)} hours"
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT
                platform,
                COUNT(*) AS total,
                SUM(CASE WHEN success = 1 THEN 1 ELSE 0 END) AS ok,
                SUM(CASE WHEN success = 0 THEN 1 ELSE 0 END) AS failed,
                ROUND(AVG(duration_ms), 0) AS avg_ms,
                MAX(created_at) AS last_at
            FROM scraper_logs
            WHERE created_at >= datetime('now', ?)
            GROUP BY platform
            ORDER BY total DESC
            """,
            (window,),
        )
        platforms = []
        for row in cursor.fetchall():
            d = dict(row)
            total = int(d.get("total") or 0)
            ok = int(d.get("ok") or 0)
            d["total"] = total
            d["ok"] = ok
            d["failed"] = int(d.get("failed") or 0)
            d["avg_ms"] = int(d.get("avg_ms") or 0)
            d["success_rate"] = round((ok / total) * 100.0, 1) if total > 0 else 100.0
            platforms.append(d)

        cursor.execute(
            """
            SELECT id, platform, url, duration_ms, error_message, created_at
            FROM scraper_logs
            WHERE success = 0 AND created_at >= datetime('now', ?)
            ORDER BY created_at DESC, id DESC
            LIMIT 40
            """,
            (window,),
        )
        recent_errors = [dict(r) for r in cursor.fetchall()]

        return {
            "window_hours": int(hours),
            "platforms": platforms,
            "recent_errors": recent_errors,
        }


def get_setting(key: str, default: Optional[str] = None) -> Optional[str]:
    """Read a runtime setting from app_settings."""
    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT value FROM app_settings WHERE key = ? LIMIT 1", (str(key),))
            row = cursor.fetchone()
            if row:
                return str(row["value"])
    except Exception:
        pass
    return default


def set_setting(key: str, value: Any) -> None:
    """Persist a runtime setting to app_settings."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO app_settings (key, value, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = CURRENT_TIMESTAMP
            """,
            (str(key), str(value)),
        )
        conn.commit()


def get_all_settings() -> Dict[str, str]:
    """Return all runtime settings as a dictionary."""
    defaults = {
        "check_interval": str(os.getenv("CHECK_INTERVAL", "900")),
        "polling_paused": "0",
        "free_plan_limit": "0",
        "apify_check_interval": str(os.getenv("APIFY_CHECK_INTERVAL", "21600")),
        "apify_monthly_budget": str(os.getenv("APIFY_MONTHLY_BUDGET", "4.50")),
    }
    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT key, value FROM app_settings")
            for row in cursor.fetchall():
                defaults[str(row["key"])] = str(row["value"])
    except Exception:
        pass
    return defaults


def upsert_user_profile(user_id: int, username: str = "", first_name: str = "") -> None:
    """Save or refresh a Telegram user's username and first name without overwriting pincode/plan."""
    if not user_id:
        return
    try:
        uname = str(username or "").lstrip("@").strip()[:64]
        fname = str(first_name or "").strip()[:100]
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO user_settings (user_id, pincode, username, first_name, updated_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = CASE WHEN excluded.username != '' THEN excluded.username ELSE user_settings.username END,
                    first_name = CASE WHEN excluded.first_name != '' THEN excluded.first_name ELSE user_settings.first_name END,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (int(user_id), DEFAULT_PINCODE, uname, fname),
            )
            conn.commit()
    except Exception:
        pass


def update_user_plan(
    user_id: int,
    plan: str = "free",
    max_products: Optional[int] = None,
    tags: Optional[str] = None,
) -> bool:
    """Update a user's SaaS tier (free/vip), product quota limit (0 = inherit global), and optional CRM tags."""
    norm_plan = "vip" if str(plan).strip().lower() in ("vip", "pro", "paid", "unlimited") else "free"
    if max_products is None:
        limit_val = 9999 if norm_plan == "vip" else 0
    else:
        limit_val = max(0, int(max_products))

    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO user_settings (user_id, pincode, plan, max_products, tags, updated_at)
            VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(user_id) DO UPDATE SET
                plan = excluded.plan,
                max_products = excluded.max_products,
                tags = CASE WHEN ? IS NOT NULL THEN excluded.tags ELSE user_settings.tags END,
                updated_at = CURRENT_TIMESTAMP
            """,
            (int(user_id), DEFAULT_PINCODE, norm_plan, limit_val, str(tags or ""), tags),
        )
        conn.commit()
        return True


def can_user_track_more(user_id: int, item_id: Optional[str] = None, platform: Optional[str] = None) -> tuple:
    """Check whether a user can track an additional product.
    Returns (allowed: bool, active_count: int, max_allowed: int, plan: str).
    `max_products == 0` inherits global `free_plan_limit`; `effective_limit <= 0` means Unlimited.
    Updating an existing active item for the same (platform, item_id) is always allowed.
    """
    try:
        global_limit = max(0, int(get_setting("free_plan_limit", "0") or 0))
    except (TypeError, ValueError):
        global_limit = 0

    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT COUNT(*) AS cnt FROM tracked_products WHERE user_id = ? AND is_active = 1",
            (int(user_id),),
        )
        active_count = int((cursor.fetchone() or {"cnt": 0})["cnt"])

        cursor.execute(
            "SELECT COALESCE(plan, 'free') AS plan, COALESCE(max_products, 0) AS max_products FROM user_settings WHERE user_id = ?",
            (int(user_id),),
        )
        row = cursor.fetchone()
        plan = str(row["plan"]) if row else "free"
        row_limit = int(row["max_products"]) if row else 0
        effective_limit = row_limit if row_limit > 0 else global_limit

        if plan == "vip":
            return (True, active_count, max(row_limit, 9999), plan)

        if item_id and platform:
            cursor.execute(
                "SELECT id FROM tracked_products WHERE user_id = ? AND platform = ? AND asin = ? AND is_active = 1 LIMIT 1",
                (int(user_id), platform, item_id),
            )
            if cursor.fetchone():
                return (True, active_count, effective_limit, plan)

        if effective_limit <= 0:
            return (True, active_count, 0, plan)
        return (active_count < effective_limit, active_count, effective_limit, plan)


def get_all_active_chat_ids() -> List[int]:
    """Return all distinct user/chat IDs known to the bot for broadcasts."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT DISTINCT chat_id AS uid FROM tracked_products WHERE chat_id IS NOT NULL
            UNION
            SELECT DISTINCT user_id AS uid FROM user_settings WHERE user_id IS NOT NULL
            """
        )
        return [int(r["uid"]) for r in cursor.fetchall() if r["uid"]]
