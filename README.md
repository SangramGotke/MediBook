# MediBook — Offline Desktop Medical Assistance & Billing

MediBook is a zero-cost, 100% offline **desktop application** built with **pure Python 3.10+ (zero external runtime dependencies) + SQLite**. It starts in under half a second, manages tablet inventory (rates, generic/salt names, expiry dates, racks), imports wholesaler/biller CSVs, generates bills with printable receipts, and provides **Admin Role & Privilege Design with Realtime User View**.

## Documentation & Architecture
- See **[ARCHITECTURE.md](ARCHITECTURE.md)** for the full **Feature Matrix, Step-by-Step Usage Guide, Runtime Flow Diagrams, Schema Reference, and Module Map**.

## Quick Launch (Desktop App)
- Double-click **`start_medibook.bat`** (or run `create_desktop_shortcut.ps1` to create a Desktop shortcut).
- Or from terminal:
  ```bash
  python run.py
  ```
- Optional standalone `.exe` bundle: run `build_desktop.bat` (creates `dist/MediBook/MediBook.exe`).

## Core Features
- **App Users, Realtime View & Privilege Designer**: Dedicated two-column admin studio to create staff accounts, pick role presets (`Admin`, `Pharmacist`, `Biller`, `Viewer`), customize 7 granular privileges, monitor live online presence, revoke sessions, and watch the realtime audit stream.
- **Quick Bill POS**: Search by tablet brand name, generic/salt name, batch, or rack; blocks expired stock; supports discount %, MRP-inclusive or +GST billing; generates printable/PDF receipts.
- **Medicines & Generic Substitutes**: Tracks brand name, generic/salt name, rate (MRP), stock, expiry status (`Valid` / `Expiring Soon` / `Expired`), and 1-click **Find Same Generic** substitutes.
- **Biller CSV Import**: Drag-and-drop CSV files from distributors/billers with flexible header mapping, date normalization (`YYYY-MM-DD`, `MM/YYYY`, `Mon-YYYY`), validation preview, and bulk SQLite upsert.
