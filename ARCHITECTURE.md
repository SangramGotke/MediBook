# MediBook — Features, Usage & Architecture Map

This document is the single source of truth for maintaining **MediBook** (`https://github.com/SangramGotke/MediBook`): what every feature does, how staff use it day-to-day, how it works internally, and where each module lives.

---

## 1. System Architecture Map

```mermaid
flowchart TD
    Launch["Desktop Launchers<br/>(MediBook.pyw / start_medibook.bat / run.py)"] --> Window["Standalone Desktop Window<br/>(Edge/Chrome --app mode)"]
    Launch --> Server["Pure-Stdlib ThreadingHTTPServer<br/>(127.0.0.1:8765, <0.5s startup)"]
    Window -->|"HTTP REST + SSE /api/events"| Server

    subgraph Backend["Python Standard Library Backend (app/)"]
        Main["server.py<br/>HTTP Router, Static Cache, SSE & RBAC"]
        Auth["auth.py<br/>PBKDF2 Auth, Sessions, Privileges, Audit"]
        Services["services.py<br/>Medicines, CSV Importer, Billing, KPIs"]
        Events["events.py<br/>Thread-Safe SSE Realtime Pub/Sub"]
        DB["db.py<br/>SQLite WAL Connection & Schema"]
    end

    Server --> Main
    Main --> Auth
    Main --> Services
    Main --> Events
    Auth --> DB
    Services --> DB
    DB --> SQLite[("Local SQLite Vault<br/>medibook.db")]
```

### Module Responsibility Map

| File | Purpose |
| :--- | :--- |
| [run.py](run.py) | Instant-start CLI/desktop server launcher (<0.5s cold start); checks port via instant `bind()`, reuses running instance, opens standalone app window. |
| [MediBook.pyw](MediBook.pyw) | Windowless Windows launcher (`pythonw.exe`) with zero terminal popup. |
| [start_medibook.bat](start_medibook.bat) | Double-click Windows launcher. |
| [create_desktop_shortcut.ps1](create_desktop_shortcut.ps1) | Creates a `MediBook` shortcut on the Windows Desktop. |
| [MediBook.spec](MediBook.spec) & [build_desktop.bat](build_desktop.bat) | Optional PyInstaller build config for a standalone `dist/MediBook/MediBook.exe`. |
| [app/db.py](app/db.py) | SQLite connection factory (`WAL`, `NORMAL` sync, foreign keys), schema DDL, safe column migrations, and frozen-exe path handling. |
| [app/auth.py](app/auth.py) | Password hashing (`PBKDF2-HMAC-SHA256`), session token lifecycle, Role Presets (`admin`, `pharmacist`, `biller`, `viewer`), granular permission checks, and `audit_logs`. |
| [app/events.py](app/events.py) | Zero-dependency thread-safe `queue.Queue` Server-Sent Events (SSE) broadcaster for live UI & privilege updates. |
| [app/services.py](app/services.py) | Medicine CRUD, expiry & stock status computation, generic/salt substitute lookup, tolerant CSV parser & bulk upsert, atomic billing, void/stock restoration, and dashboard KPIs. |
| [app/server.py](app/server.py) | Pure-stdlib `ThreadingHTTPServer` HTTP router, RAM-cached static asset server, `require_perm(...)` RBAC guards, and SSE `/api/events` stream. |
| [app/static/index.html](app/static/index.html) | Offline SPA layout: Auth Gate, Quick Bill POS, Medicines, Biller CSV, Overview, Bills History, App Users & Privilege Designer, Shop Settings. |
| [app/static/styles.css](app/static/styles.css) | Offline Gen-Z Bento styling (white + medical blue + emerald green + soft red alerts) and `@media print` receipt styles. |
| [app/static/app.js](app/static/app.js) | Frontend state, permission-driven tab/button gating, SSE listener, POS cart math, CSV preview/commit, and User Privilege Designer. |

---

## 2. Feature & Privilege Matrix

Every user receives a **Role Preset** plus 7 individually toggleable **Granular Privileges**:

| Privilege Key | What It Controls | Admin | Pharmacist | Biller | Viewer |
| :--- | :--- | :---: | :---: | :---: | :---: |
| `can_bill` | Quick Bill POS, generate customer bills, print receipts | Yes | Yes | Yes | No |
| `can_manage_inventory` | Add, edit, delete tablets, rates, stock, expiry dates | Yes | Yes | No | No |
| `can_import_csv` | Upload biller CSV files, bulk upsert, export CSV | Yes | Yes | No | No |
| `can_void_bills` | Void PAID bills and restore deducted stock | Yes | No | No | No |
| `can_view_reports` | Overview dashboard (Revenue, Expiry/Stock Radar) & Bill History | Yes | Yes | Yes | Yes |
| `can_manage_settings` | Edit Shop Name, Address, Drug License, GSTIN, Currency, Alert Days | Yes | No | No | No |
| `can_manage_users` | Access **App Users** page: design users, edit privileges live, suspend accounts, view Audit Stream | Yes | No | No | No |

> **Admin Safety Guard:** The backend prevents demoting or suspending the last active `admin` account so you can never lock yourself out.

---

## 3. How to Use MediBook (Step-by-Step)

### A. First-Time Setup & Desktop Launch
1. Run `start_medibook.bat` (or run `create_desktop_shortcut.ps1` once to put **MediBook** on your Desktop).
2. On first launch, the **Create Primary Admin** screen appears. Enter your Full Name, Username, and Password/PIN.
3. Once inside, click **Load Sample Medicines** (optional) or head to **Biller CSV** / **Medicines** to populate your shelf.

### B. Designing Users & Privileges in Real Time (**App Users** tab)
1. Open **App Users**.
2. Use the right-hand **Design User & Privileges** column:
   - Enter Full Name, Username, and Password/PIN.
   - Choose a **Role Preset** (`Admin`, `Pharmacist`, `Biller`, or `Viewer`) to auto-fill privileges, then toggle any individual switch to customize.
   - Watch the **Live Access Preview** badges update before saving.
3. Click any existing person in the left **App Users & Realtime Presence** table to edit their privileges, reset their password, suspend their account, or click **Sign Out** to revoke active sessions immediately.
4. The **Realtime Activity Stream** below the user list shows logins, bills generated, CSV imports, and permission edits as they happen.

### C. Keyboard-First Billing Counter (**Billing Counter** tab)
1. Press `/` or `F2` to focus search and type a brand name (`Dolo 650`), generic salt (`Paracetamol`), batch, or rack (`A-01`).
2. Use `ArrowUp` / `ArrowDown` and press `Enter` (or click any row) to add an item; the search bar clears automatically for the next medicine.
3. Expired or out-of-stock tablets are blocked automatically; **Low Stock** and **Near Expiry** badges appear inline in search results and bill rows.
4. Edit **Qty** or **Rate** inline directly in the middle bill table, pick a single payment mode (**`CASH`**, **`UPI`**, or **`UDHAAR`** credit — customer name required for `UDHAAR`), and press `Ctrl+Enter` (or click **Save & Print**) to deduct stock atomically and open the receipt.

### D. Udhaar Ledger & 1-Click Payment Collection (**Udhaar** tab)
1. Open **Udhaar** from the left rail (or click the **Pending Udhaar** card on **Home**).
2. Click **Collect Payment** on any customer row to record a full or partial settlement in `CASH` or `UPI`; the customer's balance and linked bills update atomically.

### E. Biller CSV Import & 1-Click SQLite Backup
1. Drop any `.csv` file from your wholesaler/biller in **Biller CSV** (auto-detects `name`/`tablet`, `generic_name`/`salt`, `rate`/`mrp`, `stock`/`qty`, `expiry_date`/`exp` and dates like `YYYY-MM-DD`, `MM/YYYY`, `Mon-YYYY`).
2. Use **Backup Database** on the left rail or **Home** view (`GET /api/backup/sqlite` or `POST /api/backup/local`) to save a WAL-safe, integrity-checked `.db` snapshot to your PC or USB drive.

---

## 4. How It Functions Internally

```mermaid
sequenceDiagram
    participant Admin as Admin Window
    participant API as server.py + auth.py
    participant DB as SQLite (WAL)
    participant SSE as events.py (SSE)
    participant Staff as Staff Window

    Admin->>API: PUT /api/users/{id} (edit privileges / suspend)
    API->>DB: Update users.permissions_json + audit_logs
    API->>SSE: publish("users_updated")
    SSE-->>Staff: event: users_updated
    Staff->>API: GET /api/auth/me
    API-->>Staff: Updated permissions (or 401 if suspended)
    Staff->>Staff: Re-render tabs/buttons or lock screen immediately
```

### Database Schema Summary (Integer-Paise Accounting)
- `medicines`: Master inventory (`name`, `generic_name`, `category`, `manufacturer`, `batch_no`, `rate_paise`, `gst_percent`, `stock`, `min_stock`, `expiry_date`, `rack_location`, `notes`).
- `customers` & `udhaar_transactions`: Village/clinic credit accounts (`name`, `phone`, `balance_paise`) and immutable ledger entries (`DEBIT`, `PAYMENT`, `VOID_REVERSAL`).
- `bills` & `bill_items`: Invoices (`bill_no`, `customer_id`, `payment_mode` `CASH`/`UPI`/`UDHAAR`, `subtotal_paise`, `discount_paise`, `tax_paise`, `total_paise`, `paid_paise`, `balance_paise`, `status` `PAID`/`VOID`, `created_by_user_id`, `created_by_username`) and line items (`rate_paise`, `line_total_paise`).
- `users` & `sessions`: PBKDF2-HMAC-SHA256 password hashes with random salts, JSON privilege flags, active state, `last_seen_at` presence timestamp, and 14-day local session tokens.
- `audit_logs`: Immutable trail of `actor_username`, `action`, `target`, `details`, and timestamp.
- `shop_settings`: Key-value store for pharmacy receipt header, currency symbol, and expiry warning window.

---

## 5. Testing & Maintenance Commands

```bash
# Run full automated test suite (uses isolated temp SQLite DB)
python -m unittest discover -s tests -v

# Run local server in terminal mode
python run.py --browser

# Build standalone Windows .exe bundle (optional)
build_desktop.bat
```
