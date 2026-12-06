"""Core business logic for MediBook: medicines, CSV biller import, and billing."""

from __future__ import annotations

import calendar
import csv
import io
import re
import sqlite3
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from app.db import now_iso

ALLOWED_PAYMENT_MODES = {"CASH", "UPI", "UDHAAR"}


def to_paise(amount: Any, field_name: str = "amount") -> int:
    """Convert a decimal rupee/currency amount into exact integer minor units (paise)."""
    if isinstance(amount, bool):
        raise ValidationError(f"Invalid {field_name}: '{amount}'")
    if isinstance(amount, int):
        return amount * 100
    text = re.sub(r"[₹$€£,\s%]", "", str(amount).strip())
    text = re.sub(r"^(?:rs\.?|inr)\s*", "", text, flags=re.IGNORECASE)
    try:
        dec = Decimal(text)
    except (InvalidOperation, ValueError) as exc:
        raise ValidationError(f"Invalid {field_name}: '{amount}'") from exc
    return int((dec * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def from_paise(paise: int | None) -> float:
    """Convert integer minor units (paise) to a 2-decimal display float."""
    return round(int(paise or 0) / 100.0, 2)

MONTH_MAP = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

HEADER_ALIASES: dict[str, set[str]] = {
    "name": {
        "name", "medicine", "medicinename", "tablet", "tabletname", "item",
        "itemname", "product", "productname", "brand", "brandname", "drug", "drugname",
    },
    "generic_name": {
        "genericname", "generic", "generalname", "general", "salt", "composition",
        "molecule", "ingredient", "ingredients", "formula", "saltcomposition",
    },
    "category": {"category", "type", "form", "dosageform", "unittype", "packtype"},
    "manufacturer": {"manufacturer", "mfg", "company", "supplier", "vendor", "make"},
    "batch_no": {"batchno", "batch", "batchnumber", "lot", "lotno"},
    "rate": {
        "rate", "price", "mrp", "unitprice", "sellingprice", "sellingrate",
        "unitrate", "saleprice", "salerate", "amount",
    },
    "gst_percent": {"gstpercent", "gst", "tax", "taxpercent", "gstrate"},
    "stock": {
        "stock", "qty", "quantity", "units", "count", "available", "openingstock",
        "balance", "strips", "tablets",
    },
    "min_stock": {"minstock", "reorderlevel", "minqty", "threshold", "alertqty"},
    "expiry_date": {
        "expirydate", "expiry", "exp", "expdate", "validtill", "bestbefore", "expiredate",
    },
    "rack_location": {"racklocation", "rack", "shelf", "location", "bin"},
    "notes": {"notes", "note", "remarks", "remark", "description"},
}

ALLOWED_CATEGORIES = {
    "Tablet", "Capsule", "Syrup", "Injection", "Drops",
    "Ointment", "Inhaler", "Powder", "Surgical", "Other",
}


class ValidationError(ValueError):
    """Raised when user input or business rules fail validation."""


def _normalize_header(raw: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (raw or "").strip().lower())


def parse_number(raw: Any, default: float | None = None, field_name: str = "value") -> float:
    """Parse numeric strings such as '₹45.50' or '1,200' safely."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if default is not None:
            return default
        raise ValidationError(f"Missing required numeric field: {field_name}")
    if isinstance(raw, (int, float)):
        return float(raw)
    cleaned = re.sub(r"[₹$€£,\s%]", "", str(raw).strip())
    cleaned = re.sub(r"^(?:rs\.?|inr)\s*", "", cleaned, flags=re.IGNORECASE)
    try:
        return float(cleaned)
    except ValueError as exc:
        raise ValidationError(f"Invalid {field_name}: '{raw}'") from exc


def parse_int(raw: Any, default: int | None = None, field_name: str = "value") -> int:
    """Parse integer strings safely."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if default is not None:
            return default
        raise ValidationError(f"Missing required integer field: {field_name}")
    num = parse_number(raw, default=None, field_name=field_name)
    if num < 0:
        raise ValidationError(f"{field_name} cannot be negative")
    return int(round(num))


def parse_expiry_date(raw: str) -> str:
    """Normalize common pharmacy expiry date formats into ISO YYYY-MM-DD."""
    text = (raw or "").strip()
    if not text:
        raise ValidationError("Expiry date is required")

    # 1. Exact YYYY-MM-DD or YYYY/MM/DD
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y"):
        try:
            dt = datetime.strptime(text, fmt).date()
            return dt.isoformat()
        except ValueError:
            pass

    # 2. Month-Year numeric: MM/YYYY, MM-YYYY, YYYY-MM, YYYY/MM -> last day of month
    m = re.fullmatch(r"(\d{4})[-/](\d{1,2})", text)
    if m:
        year, month = int(m.group(1)), int(m.group(2))
        if 1 <= month <= 12 and 1900 <= year <= 2100:
            last_day = calendar.monthrange(year, month)[1]
            return date(year, month, last_day).isoformat()

    m = re.fullmatch(r"(\d{1,2})[-/](\d{2,4})", text)
    if m:
        month, year = int(m.group(1)), int(m.group(2))
        if year < 100:
            year += 2000
        if 1 <= month <= 12 and 1900 <= year <= 2100:
            last_day = calendar.monthrange(year, month)[1]
            return date(year, month, last_day).isoformat()

    # 3. Text month: Aug-2027, Aug 2027, Aug-27, 2027-Aug
    m = re.fullmatch(r"([A-Za-z]+)[-\s/](\d{2,4})", text)
    if m and m.group(1).lower() in MONTH_MAP:
        month = MONTH_MAP[m.group(1).lower()]
        year = int(m.group(2))
        if year < 100:
            year += 2000
        last_day = calendar.monthrange(year, month)[1]
        return date(year, month, last_day).isoformat()

    m = re.fullmatch(r"(\d{4})[-\s/]([A-Za-z]+)", text)
    if m and m.group(2).lower() in MONTH_MAP:
        year = int(m.group(1))
        month = MONTH_MAP[m.group(2).lower()]
        last_day = calendar.monthrange(year, month)[1]
        return date(year, month, last_day).isoformat()

    raise ValidationError(
        f"Unrecognized expiry date '{raw}'. Use YYYY-MM-DD, DD-MM-YYYY, MM/YYYY, or Mon-YYYY."
    )


def get_settings(conn: sqlite3.Connection) -> dict[str, str]:
    """Fetch all shop settings as a flat dictionary."""
    rows = conn.execute("SELECT key, value FROM shop_settings").fetchall()
    return {row["key"]: row["value"] for row in rows}


def update_settings(conn: sqlite3.Connection, updates: dict[str, Any]) -> dict[str, str]:
    """Persist allowed shop settings updates."""
    for key, value in updates.items():
        if key == "expiry_warning_days":
            days = max(1, min(365, parse_int(value, 60, "expiry_warning_days")))
            val_str = str(days)
        else:
            val_str = str(value or "").strip()
        conn.execute(
            "INSERT INTO shop_settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, val_str),
        )
    return get_settings(conn)


def get_warning_days(conn: sqlite3.Connection) -> int:
    rows = conn.execute(
        "SELECT value FROM shop_settings WHERE key = 'expiry_warning_days'"
    ).fetchone()
    if not rows:
        return 60
    try:
        return max(1, int(rows["value"]))
    except (TypeError, ValueError):
        return 60


def enrich_medicine(
    row: sqlite3.Row | dict[str, Any],
    warning_days: int = 60,
    today: date | None = None,
) -> dict[str, Any]:
    """Attach computed expiry_status, days_to_expiry, and stock_status fields."""
    item = dict(row)
    today_date = today or date.today()
    exp_date = date.fromisoformat(item["expiry_date"])
    delta = (exp_date - today_date).days
    if delta < 0:
        expiry_status = "expired"
    elif delta <= warning_days:
        expiry_status = "expiring_soon"
    else:
        expiry_status = "valid"

    stock = int(item["stock"])
    min_stock = int(item["min_stock"])
    if stock <= 0:
        stock_status = "out_of_stock"
    elif stock <= min_stock:
        stock_status = "low_stock"
    else:
        stock_status = "in_stock"

    item["days_to_expiry"] = delta
    item["expiry_status"] = expiry_status
    item["stock_status"] = stock_status
    rate_paise = int(item.get("rate_paise") or 0)
    if rate_paise == 0 and float(item.get("rate") or 0) > 0:
        rate_paise = to_paise(item["rate"], "rate")
    item["rate_paise"] = rate_paise
    item["rate"] = from_paise(rate_paise)
    return item


def validate_medicine_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize a medicine record payload."""
    name = str(data.get("name") or "").strip()
    if not name:
        raise ValidationError("Tablet / Medicine name is required")

    generic_name = str(data.get("generic_name") or "").strip()
    category = str(data.get("category") or "Tablet").strip() or "Tablet"
    manufacturer = str(data.get("manufacturer") or "").strip()
    batch_no = str(data.get("batch_no") or "").strip()
    rack_location = str(data.get("rack_location") or "").strip()
    notes = str(data.get("notes") or "").strip()

    if data.get("rate_paise") is not None and str(data.get("rate_paise")).strip() != "":
        rate_paise = parse_int(data.get("rate_paise"), field_name="rate_paise")
    else:
        rate_val = parse_number(data.get("rate"), field_name="rate")
        if rate_val < 0:
            raise ValidationError("Rate cannot be negative")
        rate_paise = to_paise(rate_val, field_name="rate")
    if rate_paise < 0:
        raise ValidationError("Rate cannot be negative")
    rate = from_paise(rate_paise)

    gst_percent = round(parse_number(data.get("gst_percent"), default=0.0, field_name="gst_percent"), 2)
    if gst_percent < 0 or gst_percent > 100:
        raise ValidationError("GST % must be between 0 and 100")

    stock = parse_int(data.get("stock"), default=0, field_name="stock")
    min_stock = parse_int(data.get("min_stock"), default=10, field_name="min_stock")
    expiry_date = parse_expiry_date(str(data.get("expiry_date") or ""))

    return {
        "name": name,
        "generic_name": generic_name,
        "category": category,
        "manufacturer": manufacturer,
        "batch_no": batch_no,
        "rate": rate,
        "rate_paise": rate_paise,
        "gst_percent": gst_percent,
        "stock": stock,
        "min_stock": min_stock,
        "expiry_date": expiry_date,
        "rack_location": rack_location,
        "notes": notes,
    }


def list_medicines(
    conn: sqlite3.Connection,
    search: str = "",
    status: str = "all",
    category: str = "",
    sort: str = "name",
    limit: int = 500,
    offset: int = 0,
) -> dict[str, Any]:
    """Search, filter, sort, and enrich medicines fast from SQLite."""
    warning_days = get_warning_days(conn)
    today = date.today()
    today_iso = today.isoformat()
    warn_iso = (today + timedelta(days=warning_days)).isoformat()

    where_clauses: list[str] = []
    params: list[Any] = []

    tokens = [tok.strip() for tok in (search or "").split() if tok.strip()]
    for tok in tokens:
        like_val = f"%{tok}%"
        where_clauses.append(
            "(name LIKE ? OR generic_name LIKE ? OR batch_no LIKE ? OR manufacturer LIKE ? OR rack_location LIKE ?)"
        )
        params.extend([like_val, like_val, like_val, like_val, like_val])

    if category and category.lower() != "all":
        where_clauses.append("LOWER(category) = LOWER(?)")
        params.append(category.strip())

    status_key = (status or "all").lower()
    if status_key == "expired":
        where_clauses.append("expiry_date < ?")
        params.append(today_iso)
    elif status_key == "expiring_soon":
        where_clauses.append("expiry_date >= ? AND expiry_date <= ?")
        params.extend([today_iso, warn_iso])
    elif status_key == "valid":
        where_clauses.append("expiry_date > ?")
        params.append(warn_iso)
    elif status_key == "low_stock":
        where_clauses.append("stock > 0 AND stock <= min_stock")
    elif status_key == "out_of_stock":
        where_clauses.append("stock <= 0")
    elif status_key == "in_stock":
        where_clauses.append("stock > 0")
    elif status_key == "sellable":
        where_clauses.append("stock > 0 AND expiry_date >= ?")
        params.append(today_iso)

    where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

    order_map = {
        "name": "name COLLATE NOCASE ASC, expiry_date ASC",
        "expiry": "expiry_date ASC, name COLLATE NOCASE ASC",
        "rate_asc": "rate ASC, name COLLATE NOCASE ASC",
        "rate_desc": "rate DESC, name COLLATE NOCASE ASC",
        "stock_asc": "stock ASC, name COLLATE NOCASE ASC",
        "recent": "updated_at DESC, id DESC",
    }
    order_sql = order_map.get(sort, order_map["name"])

    total = conn.execute(
        f"SELECT COUNT(*) AS c FROM medicines {where_sql}", params
    ).fetchone()["c"]

    rows = conn.execute(
        f"SELECT * FROM medicines {where_sql} ORDER BY {order_sql} LIMIT ? OFFSET ?",
        [*params, max(1, min(2000, limit)), max(0, offset)],
    ).fetchall()

    items = [enrich_medicine(r, warning_days=warning_days, today=today) for r in rows]
    return {"items": items, "total": total, "warning_days": warning_days}


def create_medicine(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    """Insert a new medicine tablet/item and return the enriched record."""
    clean = validate_medicine_payload(payload)
    ts = now_iso()
    cur = conn.execute(
        """
        INSERT INTO medicines (
            name, generic_name, category, manufacturer, batch_no,
            rate, rate_paise, gst_percent, stock, min_stock, expiry_date,
            rack_location, notes, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            clean["name"], clean["generic_name"], clean["category"], clean["manufacturer"],
            clean["batch_no"], clean["rate"], clean["rate_paise"], clean["gst_percent"],
            clean["stock"], clean["min_stock"], clean["expiry_date"], clean["rack_location"],
            clean["notes"], ts, ts,
        ),
    )
    row = conn.execute("SELECT * FROM medicines WHERE id = ?", (cur.lastrowid,)).fetchone()
    return enrich_medicine(row, warning_days=get_warning_days(conn))


def update_medicine(conn: sqlite3.Connection, medicine_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    """Update an existing medicine record."""
    existing = conn.execute("SELECT * FROM medicines WHERE id = ?", (medicine_id,)).fetchone()
    if not existing:
        raise LookupError("Medicine not found")
    merged = dict(existing)
    if "rate" in payload and "rate_paise" not in payload:
        merged.pop("rate_paise", None)
    merged.update({k: v for k, v in payload.items() if v is not None})
    clean = validate_medicine_payload(merged)
    ts = now_iso()
    conn.execute(
        """
        UPDATE medicines SET
            name = ?, generic_name = ?, category = ?, manufacturer = ?, batch_no = ?,
            rate = ?, rate_paise = ?, gst_percent = ?, stock = ?, min_stock = ?, expiry_date = ?,
            rack_location = ?, notes = ?, updated_at = ?
        WHERE id = ?
        """,
        (
            clean["name"], clean["generic_name"], clean["category"], clean["manufacturer"],
            clean["batch_no"], clean["rate"], clean["rate_paise"], clean["gst_percent"],
            clean["stock"], clean["min_stock"], clean["expiry_date"], clean["rack_location"],
            clean["notes"], ts, medicine_id,
        ),
    )
    row = conn.execute("SELECT * FROM medicines WHERE id = ?", (medicine_id,)).fetchone()
    return enrich_medicine(row, warning_days=get_warning_days(conn))


def delete_medicine(conn: sqlite3.Connection, medicine_id: int) -> None:
    """Delete a medicine record."""
    cur = conn.execute("DELETE FROM medicines WHERE id = ?", (medicine_id,))
    if cur.rowcount == 0:
        raise LookupError("Medicine not found")


def find_generic_alternatives(conn: sqlite3.Connection, medicine_id: int) -> dict[str, Any]:
    """Find alternative brands sharing the same generic/salt name."""
    target = conn.execute("SELECT * FROM medicines WHERE id = ?", (medicine_id,)).fetchone()
    if not target:
        raise LookupError("Medicine not found")
    warning_days = get_warning_days(conn)
    generic = (target["generic_name"] or "").strip()
    if not generic:
        return {"target": enrich_medicine(target, warning_days), "alternatives": []}

    rows = conn.execute(
        """
        SELECT * FROM medicines
        WHERE id != ? AND LOWER(TRIM(generic_name)) = LOWER(?)
        ORDER BY (stock > 0) DESC, expiry_date DESC, rate ASC
        """,
        (medicine_id, generic),
    ).fetchall()
    return {
        "target": enrich_medicine(target, warning_days),
        "alternatives": [enrich_medicine(r, warning_days) for r in rows],
    }


def _decode_csv_bytes(raw_bytes: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def _map_csv_headers(fieldnames: list[str]) -> dict[str, str]:
    """Map canonical medicine field -> original CSV header name."""
    mapping: dict[str, str] = {}
    for orig in fieldnames:
        norm = _normalize_header(orig)
        if not norm:
            continue
        for canonical, aliases in HEADER_ALIASES.items():
            if canonical not in mapping and norm in aliases:
                mapping[canonical] = orig
                break
    return mapping


def parse_biller_csv(raw_bytes: bytes) -> dict[str, Any]:
    """Parse and validate a biller CSV file without writing to the database."""
    text = _decode_csv_bytes(raw_bytes)
    if not text.strip():
        raise ValidationError("Uploaded CSV file is empty")

    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel

    reader = csv.DictReader(io.StringIO(text), dialect=dialect)
    if not reader.fieldnames:
        raise ValidationError("CSV file has no header row")

    col_map = _map_csv_headers(list(reader.fieldnames))
    missing_req = [c for c in ("name", "rate", "expiry_date") if c not in col_map]
    if missing_req:
        raise ValidationError(
            f"Missing required CSV column(s): {', '.join(missing_req)}. "
            "Expected headers such as: name, generic_name, rate, stock, expiry_date."
        )

    valid_rows: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    total_rows = 0

    for idx, raw_row in enumerate(reader, start=2):
        # Skip completely blank lines
        if not any((v or "").strip() for v in raw_row.values() if v is not None):
            continue
        total_rows += 1
        extracted = {
            canonical: (raw_row.get(orig_col) or "").strip()
            for canonical, orig_col in col_map.items()
        }
        try:
            clean = validate_medicine_payload(extracted)
            valid_rows.append(clean)
        except ValidationError as exc:
            errors.append({
                "row": idx,
                "name": extracted.get("name", ""),
                "error": str(exc),
            })

    return {
        "detected_columns": col_map,
        "total_rows": total_rows,
        "valid_count": len(valid_rows),
        "error_count": len(errors),
        "valid_rows": valid_rows,
        "errors": errors[:100],
    }


def commit_csv_import(
    conn: sqlite3.Connection,
    rows: list[dict[str, Any]],
    mode: str = "upsert_add",
) -> dict[str, int]:
    """Bulk-import validated medicine rows in a single SQLite transaction."""
    if mode not in {"upsert_add", "upsert_replace", "insert_only"}:
        raise ValidationError("Invalid import mode")

    inserted = 0
    updated = 0
    ts = now_iso()

    for raw in rows:
        clean = validate_medicine_payload(raw)
        existing = None
        if mode != "insert_only":
            if clean["batch_no"]:
                existing = conn.execute(
                    """
                    SELECT id, stock FROM medicines
                    WHERE LOWER(name) = LOWER(?) AND LOWER(batch_no) = LOWER(?)
                    LIMIT 1
                    """,
                    (clean["name"], clean["batch_no"]),
                ).fetchone()
            else:
                existing = conn.execute(
                    """
                    SELECT id, stock FROM medicines
                    WHERE LOWER(name) = LOWER(?) AND LOWER(generic_name) = LOWER(?) AND expiry_date = ?
                    LIMIT 1
                    """,
                    (clean["name"], clean["generic_name"], clean["expiry_date"]),
                ).fetchone()

        if existing:
            new_stock = (
                int(existing["stock"]) + clean["stock"]
                if mode == "upsert_add"
                else clean["stock"]
            )
            conn.execute(
                """
                UPDATE medicines SET
                    generic_name = COALESCE(NULLIF(?, ''), generic_name),
                    category = ?,
                    manufacturer = COALESCE(NULLIF(?, ''), manufacturer),
                    rate = ?,
                    rate_paise = ?,
                    gst_percent = ?,
                    stock = ?,
                    min_stock = ?,
                    expiry_date = ?,
                    rack_location = COALESCE(NULLIF(?, ''), rack_location),
                    notes = COALESCE(NULLIF(?, ''), notes),
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    clean["generic_name"], clean["category"], clean["manufacturer"],
                    clean["rate"], clean["rate_paise"], clean["gst_percent"], new_stock, clean["min_stock"],
                    clean["expiry_date"], clean["rack_location"], clean["notes"], ts,
                    existing["id"],
                ),
            )
            updated += 1
        else:
            conn.execute(
                """
                INSERT INTO medicines (
                    name, generic_name, category, manufacturer, batch_no,
                    rate, rate_paise, gst_percent, stock, min_stock, expiry_date,
                    rack_location, notes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean["name"], clean["generic_name"], clean["category"], clean["manufacturer"],
                    clean["batch_no"], clean["rate"], clean["rate_paise"], clean["gst_percent"],
                    clean["stock"], clean["min_stock"], clean["expiry_date"], clean["rack_location"],
                    clean["notes"], ts, ts,
                ),
            )
            inserted += 1

    return {"inserted": inserted, "updated": updated, "total_processed": inserted + updated}


def export_medicines_csv(conn: sqlite3.Connection) -> str:
    """Export all inventory medicines to CSV string."""
    output = io.StringIO()
    fieldnames = [
        "name", "generic_name", "category", "manufacturer", "batch_no",
        "rate", "gst_percent", "stock", "min_stock", "expiry_date", "rack_location", "notes",
    ]
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()
    rows = conn.execute(
        f"SELECT {', '.join(fieldnames)} FROM medicines ORDER BY name COLLATE NOCASE ASC"
    ).fetchall()
    for r in rows:
        writer.writerow(dict(r))
    return output.getvalue()


def _generate_bill_no(conn: sqlite3.Connection) -> str:
    prefix = f"MB-{date.today().strftime('%Y%m%d')}-"
    row = conn.execute(
        "SELECT bill_no FROM bills WHERE bill_no LIKE ? ORDER BY id DESC LIMIT 1",
        (f"{prefix}%",),
    ).fetchone()
    seq = 1
    if row:
        try:
            seq = int(row["bill_no"].split("-")[-1]) + 1
        except (ValueError, IndexError):
            seq = 1
    return f"{prefix}{seq:04d}"


def _normalize_payment_mode(raw: str, allow_udhaar: bool = True) -> str:
    mode = (raw or "CASH").strip().upper()
    if mode not in ALLOWED_PAYMENT_MODES:
        raise ValidationError("Payment mode must be CASH, UPI, or UDHAAR")
    if mode == "UDHAAR" and not allow_udhaar:
        raise ValidationError("Payment collection must be CASH or UPI")
    return mode


def _find_or_create_customer(
    conn: sqlite3.Connection,
    name: str,
    phone: str = "",
) -> sqlite3.Row:
    clean_name = name.strip()
    clean_phone = phone.strip()
    row = None
    if clean_phone:
        row = conn.execute(
            "SELECT * FROM customers WHERE LOWER(name) = LOWER(?) AND phone = ? LIMIT 1",
            (clean_name, clean_phone),
        ).fetchone()
    if not row:
        row = conn.execute(
            "SELECT * FROM customers WHERE LOWER(name) = LOWER(?) LIMIT 1",
            (clean_name,),
        ).fetchone()
    if row:
        if clean_phone and not row["phone"]:
            conn.execute(
                "UPDATE customers SET phone = ?, updated_at = ? WHERE id = ?",
                (clean_phone, now_iso(), row["id"]),
            )
            row = conn.execute("SELECT * FROM customers WHERE id = ?", (row["id"],)).fetchone()
        return row
    ts = now_iso()
    cur = conn.execute(
        """
        INSERT INTO customers (name, phone, notes, balance_paise, created_at, updated_at)
        VALUES (?, ?, '', 0, ?, ?)
        """,
        (clean_name, clean_phone, ts, ts),
    )
    return conn.execute("SELECT * FROM customers WHERE id = ?", (cur.lastrowid,)).fetchone()


def create_bill(
    conn: sqlite3.Connection,
    payload: dict[str, Any],
    actor: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a bill using integer-paise arithmetic, validate stock/expiry, and update Udhaar."""
    items_in = payload.get("items") or []
    if not items_in:
        raise ValidationError("Add at least one medicine to generate a bill")

    raw_customer_name = str(payload.get("customer_name") or "").strip()
    customer_phone = str(payload.get("customer_phone") or "").strip()
    doctor_name = str(payload.get("doctor_name") or "").strip()
    payment_mode = _normalize_payment_mode(str(payload.get("payment_mode") or "CASH"), allow_udhaar=True)
    notes = str(payload.get("notes") or "").strip()
    tax_inclusive = bool(payload.get("tax_inclusive", True))
    allow_expired = bool(payload.get("allow_expired", False))

    if payment_mode == "UDHAAR" and (
        not raw_customer_name or raw_customer_name.lower() == "walk-in customer"
    ):
        raise ValidationError("Customer name is required for Udhaar (credit) bills")

    customer_name = raw_customer_name or "Walk-in Customer"

    discount_percent = round(
        parse_number(payload.get("discount_percent"), default=0.0, field_name="discount_percent"), 2
    )
    if discount_percent < 0 or discount_percent > 100:
        raise ValidationError("Discount % must be between 0 and 100")

    today_iso = date.today().isoformat()
    prepared_items: list[dict[str, Any]] = []
    qty_by_med: dict[int, int] = {}
    med_cache: dict[int, sqlite3.Row] = {}
    subtotal_paise = 0

    for entry in items_in:
        med_id = int(entry["medicine_id"])
        qty = parse_int(entry.get("qty"), field_name="qty")
        if qty <= 0:
            raise ValidationError("Quantity must be greater than 0")
        med = med_cache.get(med_id)
        if med is None:
            med = conn.execute("SELECT * FROM medicines WHERE id = ?", (med_id,)).fetchone()
            if not med:
                raise ValidationError(f"Medicine ID {med_id} does not exist")
            med_cache[med_id] = med

        if med["expiry_date"] < today_iso and not allow_expired:
            raise ValidationError(
                f"Cannot bill '{med['name']}' — expired on {med['expiry_date']}"
            )
        qty_by_med[med_id] = qty_by_med.get(med_id, 0) + qty
        if int(med["stock"]) < qty_by_med[med_id]:
            raise ValidationError(
                f"Insufficient stock for '{med['name']}': requested {qty_by_med[med_id]}, available {med['stock']}"
            )

        if entry.get("rate_paise") is not None and str(entry.get("rate_paise")).strip() != "":
            unit_paise = parse_int(entry.get("rate_paise"), field_name="rate_paise")
        elif entry.get("rate") is not None and str(entry.get("rate")).strip() != "":
            unit_paise = to_paise(entry.get("rate"), field_name="rate")
        else:
            unit_paise = int(med["rate_paise"] or to_paise(med["rate"], "rate"))

        if unit_paise < 0:
            raise ValidationError("Item rate cannot be negative")

        line_paise = unit_paise * qty
        subtotal_paise += line_paise
        prepared_items.append({
            "medicine_id": med_id,
            "medicine_name": med["name"],
            "generic_name": med["generic_name"],
            "batch_no": med["batch_no"],
            "expiry_date": med["expiry_date"],
            "qty": qty,
            "rate_paise": unit_paise,
            "rate": from_paise(unit_paise),
            "gst_percent": float(med["gst_percent"]),
            "line_total_paise": line_paise,
            "line_total": from_paise(line_paise),
        })

    disc_dec = Decimal(str(discount_percent)) / Decimal("100")
    discount_paise = int((Decimal(subtotal_paise) * disc_dec).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    factor_dec = Decimal("1") - disc_dec

    tax_dec_total = Decimal("0")
    for it in prepared_items:
        net_line_paise = Decimal(it["line_total_paise"]) * factor_dec
        gst_pct = Decimal(str(it["gst_percent"]))
        if gst_pct > 0:
            if tax_inclusive:
                tax_dec_total += net_line_paise - (net_line_paise / (Decimal("1") + gst_pct / Decimal("100")))
            else:
                tax_dec_total += net_line_paise * (gst_pct / Decimal("100"))

    tax_paise = int(tax_dec_total.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if tax_inclusive:
        total_paise = max(0, subtotal_paise - discount_paise)
    else:
        total_paise = max(0, subtotal_paise - discount_paise + tax_paise)

    customer_id: int | None = None
    if payment_mode == "UDHAAR" or raw_customer_name:
        if payment_mode == "UDHAAR" or customer_phone:
            cust = _find_or_create_customer(conn, customer_name, customer_phone)
            customer_id = int(cust["id"])

    if payment_mode == "UDHAAR":
        paid_paise = 0
        balance_paise = total_paise
    else:
        paid_paise = total_paise
        balance_paise = 0

    ts = now_iso()
    bill_no = _generate_bill_no(conn)

    cur = conn.execute(
        """
        INSERT INTO bills (
            bill_no, customer_id, customer_name, customer_phone, doctor_name, payment_mode,
            tax_inclusive, subtotal, subtotal_paise, discount_percent,
            discount_amount, discount_paise, tax_amount, tax_paise,
            total_amount, total_paise, paid_paise, balance_paise,
            status, notes, created_by_user_id, created_by_username, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PAID', ?, ?, ?, ?)
        """,
        (
            bill_no, customer_id, customer_name, customer_phone, doctor_name, payment_mode,
            1 if tax_inclusive else 0, from_paise(subtotal_paise), subtotal_paise, discount_percent,
            from_paise(discount_paise), discount_paise, from_paise(tax_paise), tax_paise,
            from_paise(total_paise), total_paise, paid_paise, balance_paise,
            notes, actor["id"] if actor else None, actor["username"] if actor else "", ts,
        ),
    )
    bill_id = cur.lastrowid

    for it in prepared_items:
        conn.execute(
            """
            INSERT INTO bill_items (
                bill_id, medicine_id, medicine_name, generic_name,
                batch_no, expiry_date, qty, rate, rate_paise, gst_percent,
                line_total, line_total_paise
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                bill_id, it["medicine_id"], it["medicine_name"], it["generic_name"],
                it["batch_no"], it["expiry_date"], it["qty"], it["rate"], it["rate_paise"],
                it["gst_percent"], it["line_total"], it["line_total_paise"],
            ),
        )
    for med_id, total_qty in qty_by_med.items():
        conn.execute(
            "UPDATE medicines SET stock = stock - ?, updated_at = ? WHERE id = ?",
            (total_qty, ts, med_id),
        )

    if payment_mode == "UDHAAR" and customer_id is not None and balance_paise > 0:
        conn.execute(
            "UPDATE customers SET balance_paise = balance_paise + ?, updated_at = ? WHERE id = ?",
            (balance_paise, ts, customer_id),
        )
        conn.execute(
            """
            INSERT INTO udhaar_transactions (
                customer_id, bill_id, tx_type, amount_paise, payment_mode, notes, actor_username, created_at
            ) VALUES (?, ?, 'DEBIT', ?, 'UDHAAR', ?, ?, ?)
            """,
            (
                customer_id, bill_id, balance_paise,
                f"Credit bill {bill_no}", actor["username"] if actor else "", ts,
            ),
        )

    return get_bill_detail(conn, bill_id)


def _enrich_bill_row(row: sqlite3.Row) -> dict[str, Any]:
    b = dict(row)
    b["tax_inclusive"] = bool(b["tax_inclusive"])
    for p_col, r_col in (
        ("subtotal_paise", "subtotal"),
        ("discount_paise", "discount_amount"),
        ("tax_paise", "tax_amount"),
        ("total_paise", "total_amount"),
    ):
        p_val = int(b.get(p_col) or 0)
        if p_val == 0 and float(b.get(r_col) or 0) > 0:
            p_val = to_paise(b[r_col], r_col)
        b[p_col] = p_val
        b[r_col] = from_paise(p_val)
    b["paid_paise"] = int(b.get("paid_paise") or 0)
    b["balance_paise"] = int(b.get("balance_paise") or 0)
    b["paid_amount"] = from_paise(b["paid_paise"])
    b["balance_amount"] = from_paise(b["balance_paise"])
    return b


def list_bills(
    conn: sqlite3.Connection,
    search: str = "",
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    """List past bills ordered newest first."""
    where_sql = ""
    params: list[Any] = []
    if search.strip():
        like = f"%{search.strip()}%"
        where_sql = "WHERE bill_no LIKE ? OR customer_name LIKE ? OR customer_phone LIKE ? OR doctor_name LIKE ?"
        params = [like, like, like, like]

    total = conn.execute(f"SELECT COUNT(*) AS c FROM bills {where_sql}", params).fetchone()["c"]
    rows = conn.execute(
        f"""
        SELECT b.*, (SELECT COALESCE(SUM(qty), 0) FROM bill_items bi WHERE bi.bill_id = b.id) AS item_units
        FROM bills b
        {where_sql}
        ORDER BY b.id DESC
        LIMIT ? OFFSET ?
        """,
        [*params, max(1, min(500, limit)), max(0, offset)],
    ).fetchall()
    return {"items": [_enrich_bill_row(r) for r in rows], "total": total}


def get_bill_detail(conn: sqlite3.Connection, bill_id: int) -> dict[str, Any]:
    """Fetch a single bill with all line items and shop metadata."""
    bill = conn.execute("SELECT * FROM bills WHERE id = ?", (bill_id,)).fetchone()
    if not bill:
        raise LookupError("Bill not found")
    items = conn.execute(
        "SELECT * FROM bill_items WHERE bill_id = ? ORDER BY id ASC", (bill_id,)
    ).fetchall()
    result = _enrich_bill_row(bill)
    enriched_items: list[dict[str, Any]] = []
    for row in items:
        it = dict(row)
        rp = int(it.get("rate_paise") or 0) or to_paise(it.get("rate") or 0, "rate")
        lp = int(it.get("line_total_paise") or 0) or to_paise(it.get("line_total") or 0, "line_total")
        it["rate_paise"] = rp
        it["rate"] = from_paise(rp)
        it["line_total_paise"] = lp
        it["line_total"] = from_paise(lp)
        enriched_items.append(it)
    result["items"] = enriched_items
    return result


def void_bill(
    conn: sqlite3.Connection,
    bill_id: int,
    actor: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Void a PAID bill, restore deducted stock, and reverse any unpaid Udhaar debit."""
    bill = conn.execute("SELECT * FROM bills WHERE id = ?", (bill_id,)).fetchone()
    if not bill:
        raise LookupError("Bill not found")
    if bill["status"] == "VOID":
        raise ValidationError("Bill is already voided")

    items = conn.execute("SELECT * FROM bill_items WHERE bill_id = ?", (bill_id,)).fetchall()
    ts = now_iso()
    for it in items:
        if it["medicine_id"] is not None:
            conn.execute(
                "UPDATE medicines SET stock = stock + ?, updated_at = ? WHERE id = ?",
                (it["qty"], ts, it["medicine_id"]),
            )

    unpaid_paise = int(bill["balance_paise"] or 0)
    if unpaid_paise > 0 and bill["customer_id"] is not None:
        conn.execute(
            "UPDATE customers SET balance_paise = MAX(0, balance_paise - ?), updated_at = ? WHERE id = ?",
            (unpaid_paise, ts, bill["customer_id"]),
        )
        conn.execute(
            """
            INSERT INTO udhaar_transactions (
                customer_id, bill_id, tx_type, amount_paise, payment_mode, notes, actor_username, created_at
            ) VALUES (?, ?, 'VOID_REVERSAL', ?, '', ?, ?, ?)
            """,
            (
                bill["customer_id"], bill_id, unpaid_paise,
                f"Voided bill {bill['bill_no']}", actor["username"] if actor else "", ts,
            ),
        )

    conn.execute(
        "UPDATE bills SET status = 'VOID', balance_paise = 0 WHERE id = ?",
        (bill_id,),
    )
    return get_bill_detail(conn, bill_id)


def list_customers(conn: sqlite3.Connection, search: str = "") -> list[dict[str, Any]]:
    """List saved customers for fast billing autocomplete."""
    if search.strip():
        like = f"%{search.strip()}%"
        rows = conn.execute(
            "SELECT * FROM customers WHERE name LIKE ? OR phone LIKE ? ORDER BY balance_paise DESC, name COLLATE NOCASE ASC LIMIT 30",
            (like, like),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM customers ORDER BY balance_paise DESC, name COLLATE NOCASE ASC LIMIT 50"
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["balance_amount"] = from_paise(d["balance_paise"])
        out.append(d)
    return out


def list_udhaar_accounts(
    conn: sqlite3.Connection,
    search: str = "",
    only_pending: bool = True,
) -> dict[str, Any]:
    """List customers with Udhaar balances and summary totals."""
    where_parts: list[str] = []
    params: list[Any] = []
    if only_pending:
        where_parts.append("c.balance_paise > 0")
    if search.strip():
        like = f"%{search.strip()}%"
        where_parts.append("(c.name LIKE ? OR c.phone LIKE ?)")
        params.extend([like, like])

    where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
    rows = conn.execute(
        f"""
        SELECT
            c.*,
            (SELECT COUNT(*) FROM bills b WHERE b.customer_id = c.id AND b.status = 'PAID' AND b.balance_paise > 0) AS pending_bills_count,
            (SELECT MAX(created_at) FROM udhaar_transactions t WHERE t.customer_id = c.id) AS last_activity_at
        FROM customers c
        {where_sql}
        ORDER BY c.balance_paise DESC, c.updated_at DESC
        """,
        params,
    ).fetchall()

    items: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        d["balance_amount"] = from_paise(d["balance_paise"])
        items.append(d)

    summary = conn.execute(
        "SELECT COALESCE(SUM(balance_paise), 0) AS total_paise, COUNT(*) AS cust_count FROM customers WHERE balance_paise > 0"
    ).fetchone()
    return {
        "items": items,
        "total_pending_paise": int(summary["total_paise"]),
        "total_pending_amount": from_paise(summary["total_paise"]),
        "pending_customers": int(summary["cust_count"]),
    }


def get_udhaar_ledger(conn: sqlite3.Connection, customer_id: int) -> dict[str, Any]:
    """Return customer profile, open Udhaar bills, and recent ledger transactions."""
    cust = conn.execute("SELECT * FROM customers WHERE id = ?", (customer_id,)).fetchone()
    if not cust:
        raise LookupError("Customer not found")

    tx_rows = conn.execute(
        """
        SELECT t.*, b.bill_no
        FROM udhaar_transactions t
        LEFT JOIN bills b ON b.id = t.bill_id
        WHERE t.customer_id = ?
        ORDER BY t.id DESC
        LIMIT 80
        """,
        (customer_id,),
    ).fetchall()
    transactions = []
    for t in tx_rows:
        td = dict(t)
        td["amount"] = from_paise(td["amount_paise"])
        transactions.append(td)

    open_bills_rows = conn.execute(
        "SELECT * FROM bills WHERE customer_id = ? AND status = 'PAID' AND balance_paise > 0 ORDER BY id ASC",
        (customer_id,),
    ).fetchall()

    cust_dict = dict(cust)
    cust_dict["balance_amount"] = from_paise(cust_dict["balance_paise"])
    return {
        "customer": cust_dict,
        "open_bills": [_enrich_bill_row(b) for b in open_bills_rows],
        "transactions": transactions,
    }


def collect_udhaar_payment(
    conn: sqlite3.Connection,
    customer_id: int,
    payload: dict[str, Any],
    actor: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Collect a full or partial Udhaar payment in CASH or UPI atomically."""
    cust = conn.execute("SELECT * FROM customers WHERE id = ?", (customer_id,)).fetchone()
    if not cust:
        raise LookupError("Customer not found")

    current_balance = int(cust["balance_paise"])
    if current_balance <= 0:
        raise ValidationError(f"{cust['name']} has no pending Udhaar balance")

    payment_mode = _normalize_payment_mode(str(payload.get("payment_mode") or "CASH"), allow_udhaar=False)
    notes = str(payload.get("notes") or "").strip()

    if payload.get("amount_paise") is not None and str(payload.get("amount_paise")).strip() != "":
        amount_paise = parse_int(payload.get("amount_paise"), field_name="amount_paise")
    elif payload.get("amount") is not None and str(payload.get("amount")).strip() != "":
        amount_paise = to_paise(payload.get("amount"), field_name="amount")
    else:
        amount_paise = current_balance

    if amount_paise <= 0:
        raise ValidationError("Payment amount must be greater than 0")
    if amount_paise > current_balance:
        raise ValidationError(
            f"Payment ({from_paise(amount_paise):.2f}) exceeds pending balance ({from_paise(current_balance):.2f})"
        )

    ts = now_iso()
    remaining = amount_paise
    open_bills = conn.execute(
        "SELECT id, paid_paise, balance_paise FROM bills "
        "WHERE customer_id = ? AND status = 'PAID' AND balance_paise > 0 ORDER BY id ASC",
        (customer_id,),
    ).fetchall()
    for b in open_bills:
        if remaining <= 0:
            break
        b_bal = int(b["balance_paise"])
        applied = min(remaining, b_bal)
        conn.execute(
            "UPDATE bills SET paid_paise = paid_paise + ?, balance_paise = balance_paise - ? WHERE id = ?",
            (applied, applied, b["id"]),
        )
        remaining -= applied

    conn.execute(
        "UPDATE customers SET balance_paise = balance_paise - ?, updated_at = ? WHERE id = ?",
        (amount_paise, ts, customer_id),
    )
    conn.execute(
        """
        INSERT INTO udhaar_transactions (
            customer_id, bill_id, tx_type, amount_paise, payment_mode, notes, actor_username, created_at
        ) VALUES (?, NULL, 'PAYMENT', ?, ?, ?, ?, ?)
        """,
        (
            customer_id, amount_paise, payment_mode,
            notes or f"Collected via {payment_mode}",
            actor["username"] if actor else "", ts,
        ),
    )
    return get_udhaar_ledger(conn, customer_id)


def get_dashboard_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    """Return fast KPI metrics, Udhaar totals, collections, and alerts."""
    warning_days = get_warning_days(conn)
    today = date.today()
    today_iso = today.isoformat()
    warn_iso = (today + timedelta(days=warning_days)).isoformat()

    inv = conn.execute(
        """
        SELECT
            COUNT(*) AS total_medicines,
            COALESCE(SUM(stock), 0) AS total_units,
            COALESCE(SUM(stock * rate_paise), 0) AS inventory_value_paise,
            SUM(CASE WHEN expiry_date < ? THEN 1 ELSE 0 END) AS expired_count,
            SUM(CASE WHEN expiry_date >= ? AND expiry_date <= ? THEN 1 ELSE 0 END) AS expiring_soon_count,
            SUM(CASE WHEN stock > 0 AND stock <= min_stock THEN 1 ELSE 0 END) AS low_stock_count,
            SUM(CASE WHEN stock <= 0 THEN 1 ELSE 0 END) AS out_of_stock_count
        FROM medicines
        """,
        (today_iso, today_iso, warn_iso),
    ).fetchone()

    sales = conn.execute(
        """
        SELECT
            COUNT(*) AS today_bills,
            COALESCE(SUM(total_paise), 0) AS today_billed_paise,
            COALESCE(SUM(CASE WHEN UPPER(payment_mode) = 'CASH' THEN total_paise ELSE 0 END), 0) AS today_cash_paise,
            COALESCE(SUM(CASE WHEN UPPER(payment_mode) = 'UPI' THEN total_paise ELSE 0 END), 0) AS today_upi_paise,
            COALESCE(SUM(CASE WHEN UPPER(payment_mode) = 'UDHAAR' THEN total_paise ELSE 0 END), 0) AS today_udhaar_paise
        FROM bills
        WHERE status = 'PAID' AND substr(created_at, 1, 10) = ?
        """,
        (today_iso,),
    ).fetchone()

    udhaar_collected = conn.execute(
        """
        SELECT
            COALESCE(SUM(amount_paise), 0) AS collected_paise,
            COALESCE(SUM(CASE WHEN UPPER(payment_mode) = 'CASH' THEN amount_paise ELSE 0 END), 0) AS collected_cash_paise,
            COALESCE(SUM(CASE WHEN UPPER(payment_mode) = 'UPI' THEN amount_paise ELSE 0 END), 0) AS collected_upi_paise
        FROM udhaar_transactions
        WHERE tx_type = 'PAYMENT' AND substr(created_at, 1, 10) = ?
        """,
        (today_iso,),
    ).fetchone()

    udhaar_pending = conn.execute(
        "SELECT COALESCE(SUM(balance_paise), 0) AS total_paise, COUNT(*) AS cust_count FROM customers WHERE balance_paise > 0"
    ).fetchone()

    all_sales = conn.execute(
        """
        SELECT
            COUNT(*) AS total_bills,
            COALESCE(SUM(total_paise), 0) AS total_revenue_paise
        FROM bills
        WHERE status = 'PAID'
        """
    ).fetchone()

    expiring_rows = conn.execute(
        "SELECT * FROM medicines WHERE expiry_date <= ? ORDER BY expiry_date ASC LIMIT 8",
        (warn_iso,),
    ).fetchall()

    low_stock_rows = conn.execute(
        "SELECT * FROM medicines WHERE stock <= min_stock ORDER BY stock ASC, name COLLATE NOCASE ASC LIMIT 8",
        (),
    ).fetchall()

    recent_bills = conn.execute("SELECT * FROM bills ORDER BY id DESC LIMIT 6").fetchall()

    today_cash_paise = int(sales["today_cash_paise"]) + int(udhaar_collected["collected_cash_paise"])
    today_upi_paise = int(sales["today_upi_paise"]) + int(udhaar_collected["collected_upi_paise"])
    today_collection_paise = today_cash_paise + today_upi_paise

    inv_dict = dict(inv)
    inv_dict["inventory_value"] = from_paise(inv_dict["inventory_value_paise"])

    return {
        "warning_days": warning_days,
        "inventory": inv_dict,
        "sales": {
            "today_bills": int(sales["today_bills"]),
            "today_revenue": from_paise(sales["today_billed_paise"]),
            "today_collection": from_paise(today_collection_paise),
            "today_collection_paise": today_collection_paise,
            "today_cash": from_paise(today_cash_paise),
            "today_upi": from_paise(today_upi_paise),
            "today_udhaar": from_paise(sales["today_udhaar_paise"]),
            "total_bills": int(all_sales["total_bills"]),
            "total_revenue": from_paise(all_sales["total_revenue_paise"]),
        },
        "udhaar": {
            "pending_paise": int(udhaar_pending["total_paise"]),
            "pending_amount": from_paise(udhaar_pending["total_paise"]),
            "pending_customers": int(udhaar_pending["cust_count"]),
        },
        "expiry_alerts": [enrich_medicine(r, warning_days, today) for r in expiring_rows],
        "stock_alerts": [enrich_medicine(r, warning_days, today) for r in low_stock_rows],
        "recent_bills": [_enrich_bill_row(b) for b in recent_bills],
    }


def seed_sample_data(conn: sqlite3.Connection) -> dict[str, int]:
    """Insert a helpful starter dataset of common medicines if requested."""
    today = date.today()
    samples = [
        {"name": "Dolo 650", "generic_name": "Paracetamol 650mg", "category": "Tablet", "manufacturer": "Micro Labs", "batch_no": "DL26A1", "rate": 32.0, "gst_percent": 12, "stock": 140, "min_stock": 20, "expiry_date": (today + timedelta(days=420)).isoformat(), "rack_location": "A-01"},
        {"name": "Calpol 500", "generic_name": "Paracetamol 500mg", "category": "Tablet", "manufacturer": "GSK", "batch_no": "CP509", "rate": 18.5, "gst_percent": 12, "stock": 95, "min_stock": 20, "expiry_date": (today + timedelta(days=350)).isoformat(), "rack_location": "A-02"},
        {"name": "Crocin Advance", "generic_name": "Paracetamol 650mg", "category": "Tablet", "manufacturer": "Haleon", "batch_no": "CR221", "rate": 30.0, "gst_percent": 12, "stock": 80, "min_stock": 15, "expiry_date": (today + timedelta(days=290)).isoformat(), "rack_location": "A-03"},
        {"name": "Azithral 500", "generic_name": "Azithromycin 500mg", "category": "Tablet", "manufacturer": "Alembic", "batch_no": "AZ552", "rate": 119.0, "gst_percent": 12, "stock": 48, "min_stock": 15, "expiry_date": (today + timedelta(days=310)).isoformat(), "rack_location": "B-04"},
        {"name": "Augmentin 625 Duo", "generic_name": "Amoxicillin 500mg + Clavulanic Acid 125mg", "category": "Tablet", "manufacturer": "GSK", "batch_no": "AG625", "rate": 223.0, "gst_percent": 12, "stock": 35, "min_stock": 12, "expiry_date": (today + timedelta(days=240)).isoformat(), "rack_location": "B-01"},
        {"name": "Pan-D", "generic_name": "Pantoprazole 40mg + Domperidone 30mg", "category": "Capsule", "manufacturer": "Alkem", "batch_no": "PD814", "rate": 199.0, "gst_percent": 12, "stock": 62, "min_stock": 15, "expiry_date": (today + timedelta(days=500)).isoformat(), "rack_location": "C-02"},
        {"name": "Cetzine 10mg", "generic_name": "Cetirizine 10mg", "category": "Tablet", "manufacturer": "Dr. Reddy's", "batch_no": "CZ104", "rate": 21.0, "gst_percent": 12, "stock": 110, "min_stock": 25, "expiry_date": (today + timedelta(days=450)).isoformat(), "rack_location": "C-05"},
        {"name": "Montair LC", "generic_name": "Montelukast 10mg + Levocetirizine 5mg", "category": "Tablet", "manufacturer": "Cipla", "batch_no": "MLC90", "rate": 215.0, "gst_percent": 12, "stock": 8, "min_stock": 15, "expiry_date": (today + timedelta(days=270)).isoformat(), "rack_location": "C-06"},
        {"name": "Glycomet-GP 1", "generic_name": "Glimepiride 1mg + Metformin 500mg", "category": "Tablet", "manufacturer": "USV", "batch_no": "GG112", "rate": 142.0, "gst_percent": 12, "stock": 54, "min_stock": 15, "expiry_date": (today + timedelta(days=390)).isoformat(), "rack_location": "D-01"},
        {"name": "Ecosprin 75", "generic_name": "Aspirin 75mg", "category": "Tablet", "manufacturer": "USV", "batch_no": "EC075", "rate": 6.5, "gst_percent": 12, "stock": 200, "min_stock": 30, "expiry_date": (today + timedelta(days=610)).isoformat(), "rack_location": "D-04"},
        {"name": "Benadryl Cough Syrup", "generic_name": "Diphenhydramine + Ammonium Chloride", "category": "Syrup", "manufacturer": "J&J", "batch_no": "BN330", "rate": 128.0, "gst_percent": 12, "stock": 22, "min_stock": 10, "expiry_date": (today + timedelta(days=35)).isoformat(), "rack_location": "S-02"},
        {"name": "Electral ORS", "generic_name": "Oral Rehydration Salts", "category": "Powder", "manufacturer": "FDC", "batch_no": "EL210", "rate": 22.0, "gst_percent": 5, "stock": 75, "min_stock": 20, "expiry_date": (today + timedelta(days=320)).isoformat(), "rack_location": "E-01"},
        {"name": "Volini Gel 30g", "generic_name": "Diclofenac Diethylamine Gel", "category": "Ointment", "manufacturer": "Sun Pharma", "batch_no": "VL030", "rate": 135.0, "gst_percent": 12, "stock": 16, "min_stock": 10, "expiry_date": (today + timedelta(days=190)).isoformat(), "rack_location": "F-03"},
        {"name": "Old Vitamin-C Strip", "generic_name": "Ascorbic Acid 500mg", "category": "Tablet", "manufacturer": "Abbott", "batch_no": "VC099", "rate": 28.0, "gst_percent": 12, "stock": 12, "min_stock": 10, "expiry_date": (today - timedelta(days=12)).isoformat(), "rack_location": "Q-01"},
    ]
    return commit_csv_import(conn, samples, mode="upsert_replace")
