"""SQLite database initialization, integer-paise migrations, backups, and transactions."""

from __future__ import annotations

import os
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator

if getattr(sys, "frozen", False):
    BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    APP_HOME = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "MediBook"
else:
    BUNDLE_DIR = Path(__file__).resolve().parent.parent
    APP_HOME = BUNDLE_DIR

DEFAULT_DB_PATH = APP_HOME / "data" / "medibook.db"


def get_static_dir() -> Path:
    """Return the static frontend assets directory (supports source and PyInstaller)."""
    return BUNDLE_DIR / "app" / "static"


def get_db_path() -> Path:
    """Return the active SQLite database path."""
    env_path = os.environ.get("MEDIBOOK_DB_PATH")
    if env_path:
        return Path(env_path)
    return DEFAULT_DB_PATH


def get_backup_dir() -> Path:
    """Return the local SQLite backup directory next to the active database."""
    return get_db_path().parent / "backups"


def now_iso() -> str:
    """Return current local ISO-8601 timestamp truncated to seconds."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def connect(db_path: Path | None = None) -> sqlite3.Connection:
    """Open a tuned SQLite connection with explicit transaction control and WAL mode."""
    target = db_path or get_db_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(target),
        check_same_thread=False,
        timeout=15.0,
        isolation_level=None,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA temp_store=MEMORY;")
    conn.execute("PRAGMA cache_size=-16000;")
    return conn


@contextmanager
def db_session(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    """Context manager wrapping operations in an explicit SQLite transaction."""
    conn = connect(db_path)
    conn.execute("BEGIN TRANSACTION;")
    try:
        yield conn
        if conn.in_transaction:
            conn.execute("COMMIT;")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS medicines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    generic_name TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT 'Tablet',
    manufacturer TEXT NOT NULL DEFAULT '',
    batch_no TEXT NOT NULL DEFAULT '',
    rate REAL NOT NULL CHECK(rate >= 0),
    rate_paise INTEGER NOT NULL DEFAULT 0 CHECK(rate_paise >= 0),
    gst_percent REAL NOT NULL DEFAULT 0 CHECK(gst_percent >= 0 AND gst_percent <= 100),
    stock INTEGER NOT NULL DEFAULT 0 CHECK(stock >= 0),
    min_stock INTEGER NOT NULL DEFAULT 10 CHECK(min_stock >= 0),
    expiry_date TEXT NOT NULL,
    rack_location TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_medicines_name ON medicines(name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_medicines_generic ON medicines(generic_name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_medicines_expiry ON medicines(expiry_date);
CREATE INDEX IF NOT EXISTS idx_medicines_name_batch ON medicines(name COLLATE NOCASE, batch_no COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS customers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    phone TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    balance_paise INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_customers_name ON customers(name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_customers_phone ON customers(phone);

CREATE TABLE IF NOT EXISTS bills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bill_no TEXT NOT NULL UNIQUE,
    customer_id INTEGER REFERENCES customers(id) ON DELETE SET NULL,
    customer_name TEXT NOT NULL DEFAULT 'Walk-in Customer',
    customer_phone TEXT NOT NULL DEFAULT '',
    doctor_name TEXT NOT NULL DEFAULT '',
    payment_mode TEXT NOT NULL DEFAULT 'CASH',
    tax_inclusive INTEGER NOT NULL DEFAULT 1,
    subtotal REAL NOT NULL DEFAULT 0,
    subtotal_paise INTEGER NOT NULL DEFAULT 0,
    discount_percent REAL NOT NULL DEFAULT 0,
    discount_amount REAL NOT NULL DEFAULT 0,
    discount_paise INTEGER NOT NULL DEFAULT 0,
    tax_amount REAL NOT NULL DEFAULT 0,
    tax_paise INTEGER NOT NULL DEFAULT 0,
    total_amount REAL NOT NULL DEFAULT 0,
    total_paise INTEGER NOT NULL DEFAULT 0,
    paid_paise INTEGER NOT NULL DEFAULT 0,
    balance_paise INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'PAID',
    notes TEXT NOT NULL DEFAULT '',
    created_by_user_id INTEGER,
    created_by_username TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_bills_created_at ON bills(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_bills_customer ON bills(customer_name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_bills_customer_id ON bills(customer_id);

CREATE TABLE IF NOT EXISTS bill_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bill_id INTEGER NOT NULL REFERENCES bills(id) ON DELETE CASCADE,
    medicine_id INTEGER REFERENCES medicines(id) ON DELETE SET NULL,
    medicine_name TEXT NOT NULL,
    generic_name TEXT NOT NULL DEFAULT '',
    batch_no TEXT NOT NULL DEFAULT '',
    expiry_date TEXT NOT NULL DEFAULT '',
    qty INTEGER NOT NULL CHECK(qty > 0),
    rate REAL NOT NULL,
    rate_paise INTEGER NOT NULL DEFAULT 0,
    gst_percent REAL NOT NULL DEFAULT 0,
    line_total REAL NOT NULL,
    line_total_paise INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_bill_items_bill_id ON bill_items(bill_id);

CREATE TABLE IF NOT EXISTS udhaar_transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id INTEGER NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    bill_id INTEGER REFERENCES bills(id) ON DELETE SET NULL,
    tx_type TEXT NOT NULL,
    amount_paise INTEGER NOT NULL CHECK(amount_paise >= 0),
    payment_mode TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    actor_username TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_udhaar_tx_customer ON udhaar_transactions(customer_id, id DESC);

CREATE TABLE IF NOT EXISTS shop_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    full_name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'biller',
    password_hash TEXT NOT NULL,
    password_salt TEXT NOT NULL,
    permissions_json TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1,
    last_login_at TEXT NOT NULL DEFAULT '',
    last_seen_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON sessions(user_id);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_user_id INTEGER,
    actor_username TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '',
    details TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_logs_id ON audit_logs(id DESC);
"""

DEFAULT_SETTINGS = {
    "shop_name": "MediBook Pharmacy & Care",
    "shop_tagline": "Offline Medical Assistance & Billing",
    "shop_address": "Main Market Road, Near City Clinic",
    "shop_phone": "+91 98000 00000",
    "license_no": "DL-20B/21B-00142",
    "gstin": "",
    "currency_symbol": "₹",
    "expiry_warning_days": "60",
}


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def init_db(db_path: Path | None = None) -> None:
    """Create database tables, indexes, integer-paise migrations, and default settings."""
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        conn.execute("BEGIN TRANSACTION;")

        # Safe column additions for older MediBook databases
        _ensure_column(conn, "medicines", "rate_paise", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "bills", "customer_id", "INTEGER REFERENCES customers(id) ON DELETE SET NULL")
        _ensure_column(conn, "bills", "subtotal_paise", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "bills", "discount_paise", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "bills", "tax_paise", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "bills", "total_paise", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "bills", "paid_paise", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "bills", "balance_paise", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "bills", "created_by_user_id", "INTEGER")
        _ensure_column(conn, "bills", "created_by_username", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "bill_items", "rate_paise", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "bill_items", "line_total_paise", "INTEGER NOT NULL DEFAULT 0")

        # Backfill integer paise from legacy REAL columns idempotently
        conn.execute(
            "UPDATE medicines SET rate_paise = CAST(ROUND(rate * 100) AS INTEGER) "
            "WHERE rate_paise = 0 AND rate > 0"
        )
        conn.execute(
            "UPDATE bills SET "
            "subtotal_paise = CAST(ROUND(subtotal * 100) AS INTEGER), "
            "discount_paise = CAST(ROUND(discount_amount * 100) AS INTEGER), "
            "tax_paise = CAST(ROUND(tax_amount * 100) AS INTEGER), "
            "total_paise = CAST(ROUND(total_amount * 100) AS INTEGER) "
            "WHERE total_paise = 0 AND total_amount > 0"
        )
        conn.execute(
            "UPDATE bills SET paid_paise = total_paise "
            "WHERE status = 'PAID' AND UPPER(payment_mode) != 'UDHAAR' AND paid_paise = 0 AND balance_paise = 0 AND total_paise > 0"
        )
        conn.execute(
            "UPDATE bill_items SET "
            "rate_paise = CAST(ROUND(rate * 100) AS INTEGER), "
            "line_total_paise = CAST(ROUND(line_total * 100) AS INTEGER) "
            "WHERE line_total_paise = 0 AND line_total > 0"
        )

        for key, value in DEFAULT_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO shop_settings (key, value) VALUES (?, ?)",
                (key, value),
            )
        conn.execute("COMMIT;")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()


def create_sqlite_backup(dest_path: Path, db_path: Path | None = None) -> Path:
    """Safely snapshot the active SQLite database (WAL-safe) and verify integrity."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    if dest_path.exists():
        dest_path.unlink()

    src = connect(db_path)
    dst = sqlite3.connect(str(dest_path))
    try:
        src.backup(dst)
        check = dst.execute("PRAGMA integrity_check;").fetchone()
        if not check or check[0] != "ok":
            raise RuntimeError(f"Backup integrity check failed: {check}")
    finally:
        dst.close()
        src.close()
    return dest_path
