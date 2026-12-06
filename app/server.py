"""Ultra-fast pure-stdlib HTTP + SSE server for MediBook (<0.2s cold startup)."""

from __future__ import annotations

import json
import mimetypes
import queue
import re
import tempfile
from datetime import datetime
from email.parser import BytesParser
from email.policy import default as email_policy
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from app.auth import (
    AuthError,
    ForbiddenError,
    authenticate_user,
    bootstrap_admin,
    create_user,
    has_any_users,
    list_users_and_activity,
    log_audit,
    logout_session,
    resolve_session,
    revoke_user_sessions,
    update_user,
)
from app.db import create_sqlite_backup, db_session, get_backup_dir, get_static_dir, init_db
from app.events import event_bus
from app.services import (
    ValidationError,
    collect_udhaar_payment,
    commit_csv_import,
    create_bill,
    create_medicine,
    delete_medicine,
    export_medicines_csv,
    find_generic_alternatives,
    get_bill_detail,
    get_dashboard_stats,
    get_settings,
    get_udhaar_ledger,
    list_bills,
    list_customers,
    list_medicines,
    list_udhaar_accounts,
    parse_biller_csv,
    seed_sample_data,
    update_medicine,
    update_settings,
    void_bill,
)

SESSION_COOKIE = "medibook_session"

CSV_TEMPLATE = (
    "name,generic_name,category,manufacturer,batch_no,rate,gst_percent,stock,min_stock,expiry_date,rack_location,notes\n"
    "Dolo 650,Paracetamol 650mg,Tablet,Micro Labs,DL26A1,32.00,12,100,20,2027-08-31,A-01,Fever & pain relief\n"
    "Azithral 500,Azithromycin 500mg,Tablet,Alembic,AZ552,119.00,12,50,15,09/2027,B-04,Antibiotic strip of 5\n"
    "Pan-D,Pantoprazole 40mg + Domperidone 30mg,Capsule,Alkem,PD814,199.00,12,60,15,Nov-2027,C-02,Before breakfast\n"
)


class HttpError(Exception):
    """Structured HTTP error with status code and detail message."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _guess_content_type(path: Path) -> str:
    if path.suffix == ".js":
        return "application/javascript; charset=utf-8"
    if path.suffix == ".css":
        return "text/css; charset=utf-8"
    if path.suffix == ".html":
        return "text/html; charset=utf-8"
    ctype, _ = mimetypes.guess_type(str(path))
    return ctype or "application/octet-stream"


class MediBookHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int]) -> None:
        init_db()
        self.static_dir = get_static_dir().resolve()
        self.static_cache: dict[str, tuple[int, bytes, str]] = {}
        super().__init__(server_address, MediBookHandler)

    def get_static_asset(self, rel: str) -> tuple[bytes, str] | None:
        """Serve static assets from RAM cache and auto-reload if file mtime changes."""
        target = (self.static_dir / rel).resolve()
        try:
            target.relative_to(self.static_dir)
        except ValueError:
            return None
        if not target.is_file():
            return None
        mtime_ns = target.stat().st_mtime_ns
        cached = self.static_cache.get(rel)
        if cached and cached[0] == mtime_ns:
            return cached[1], cached[2]
        data = target.read_bytes()
        ctype = _guess_content_type(target)
        self.static_cache[rel] = (mtime_ns, data, ctype)
        return data, ctype


class MediBookHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        # Silence noisy console request logs for speed and clean desktop runs
        return

    # ---------------- Request Parsing Helpers ----------------
    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or "0")
        return self.rfile.read(length) if length > 0 else b""

    def _read_json(self) -> dict[str, Any]:
        raw = self._read_body()
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise HttpError(400, "Invalid JSON payload") from exc
        if not isinstance(data, dict):
            raise HttpError(400, "Expected JSON object")
        return data

    def _read_uploaded_file(self) -> bytes:
        ctype = self.headers.get("Content-Type") or ""
        raw = self._read_body()
        if "multipart/form-data" not in ctype.lower():
            return raw
        msg = BytesParser(policy=email_policy).parsebytes(
            f"Content-Type: {ctype}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1") + raw
        )
        for part in msg.iter_parts():
            if part.get_content_disposition() == "form-data":
                payload = part.get_payload(decode=True)
                if payload is not None:
                    return payload
        raise HttpError(400, "No CSV file found in upload")

    def _extract_token(self) -> str | None:
        header_tok = self.headers.get("X-Session-Token")
        if header_tok:
            return header_tok.strip()
        auth_hdr = self.headers.get("Authorization") or ""
        if auth_hdr.lower().startswith("bearer "):
            return auth_hdr[7:].strip()
        cookie_hdr = self.headers.get("Cookie")
        if cookie_hdr:
            cookie = SimpleCookie()
            cookie.load(cookie_hdr)
            if SESSION_COOKIE in cookie:
                return cookie[SESSION_COOKIE].value
        return None

    def _current_user(self) -> dict[str, Any]:
        token = self._extract_token()
        with db_session() as conn:
            user = resolve_session(conn, token)
        if not user:
            raise HttpError(401, "Authentication required")
        return user

    def _require_perm(self, *perms: str, any_of: bool = False) -> dict[str, Any]:
        user = self._current_user()
        if user.get("role") == "admin":
            return user
        user_perms = user.get("permissions") or {}
        ok = any(bool(user_perms.get(p)) for p in perms) if any_of else all(bool(user_perms.get(p)) for p in perms)
        if not ok:
            raise HttpError(403, f"Permission denied. Required privilege: {', '.join(perms)}")
        return user

    # ---------------- Response Helpers ----------------
    def _send_bytes(
        self,
        status: int,
        data: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _send_json(
        self,
        status: int,
        payload: Any,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self._send_bytes(status, raw, "application/json; charset=utf-8", extra_headers)

    def _session_cookie_header(self, token: str, clear: bool = False) -> dict[str, str]:
        if clear:
            return {
                "Set-Cookie": f"{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
            }
        return {
            "Set-Cookie": f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={14 * 24 * 3600}"
        }

    def _handle_exception(self, exc: Exception) -> None:
        if isinstance(exc, HttpError):
            self._send_json(exc.status, {"detail": exc.detail})
        elif isinstance(exc, AuthError):
            self._send_json(401, {"detail": str(exc)})
        elif isinstance(exc, ForbiddenError):
            self._send_json(403, {"detail": str(exc)})
        elif isinstance(exc, ValidationError):
            self._send_json(400, {"detail": str(exc)})
        elif isinstance(exc, LookupError):
            self._send_json(404, {"detail": str(exc)})
        else:
            self._send_json(500, {"detail": str(exc)})

    # ---------------- HTTP Method Dispatch ----------------
    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        def qstr(key: str, default: str = "") -> str:
            vals = qs.get(key)
            return vals[0] if vals else default

        def qint(key: str, default: int, lo: int, hi: int) -> int:
            try:
                return max(lo, min(hi, int(qstr(key, str(default)))))
            except ValueError:
                return default

        try:
            # Static & Health
            if method == "GET" and path == "/":
                entry = self.server.get_static_asset("index.html")
                body, ctype = entry if entry else (b"Missing index.html", "text/plain")
                self._send_bytes(200, body, ctype, {"Cache-Control": "no-store"})
                return

            if method == "GET" and path.startswith("/static/"):
                rel = path[len("/static/"):].lstrip("/")
                entry = self.server.get_static_asset(rel)
                if not entry:
                    raise HttpError(404, "Static asset not found")
                self._send_bytes(200, entry[0], entry[1], {"Cache-Control": "no-store"})
                return

            if method == "GET" and path == "/api/health":
                self._send_json(200, {"status": "ok", "mode": "offline", "version": "2.0.0"})
                return

            # Auth
            if method == "GET" and path == "/api/auth/status":
                token = self._extract_token()
                with db_session() as conn:
                    needs_setup = not has_any_users(conn)
                    user = resolve_session(conn, token) if not needs_setup else None
                self._send_json(200, {
                    "needs_setup": needs_setup,
                    "authenticated": user is not None,
                    "user": user,
                })
                return

            if method == "POST" and path == "/api/auth/setup":
                payload = self._read_json()
                with db_session() as conn:
                    res = bootstrap_admin(conn, payload)
                event_bus.publish("users_updated", {"username": res["user"]["username"]})
                self._send_json(201, res, self._session_cookie_header(res["token"]))
                return

            if method == "POST" and path == "/api/auth/login":
                payload = self._read_json()
                with db_session() as conn:
                    res = authenticate_user(
                        conn,
                        str(payload.get("username") or ""),
                        str(payload.get("password") or ""),
                    )
                event_bus.publish("users_updated", {"username": res["user"]["username"]})
                self._send_json(200, res, self._session_cookie_header(res["token"]))
                return

            if method == "POST" and path == "/api/auth/logout":
                token = self._extract_token()
                with db_session() as conn:
                    user = resolve_session(conn, token)
                    logout_session(conn, token, actor=user)
                event_bus.publish("users_updated", {})
                self._send_json(200, {"logged_out": True}, self._session_cookie_header("", clear=True))
                return

            if method == "GET" and path == "/api/auth/me":
                self._send_json(200, self._current_user())
                return

            # SSE Events
            if method == "GET" and path == "/api/events":
                user = self._current_user()
                self._serve_sse(user)
                return

            # Users & Privilege Designer
            if method == "GET" and path == "/api/users":
                self._require_perm("can_manage_users")
                with db_session() as conn:
                    data = list_users_and_activity(conn)
                self._send_json(200, data)
                return

            if method == "POST" and path == "/api/users":
                actor = self._require_perm("can_manage_users")
                payload = self._read_json()
                with db_session() as conn:
                    created = create_user(conn, payload, actor)
                event_bus.publish("users_updated", {"user_id": created["id"], "action": "created"})
                self._send_json(201, created)
                return

            m = re.fullmatch(r"/api/users/(\d+)", path)
            if m and method == "PUT":
                actor = self._require_perm("can_manage_users")
                user_id = int(m.group(1))
                payload = self._read_json()
                with db_session() as conn:
                    updated = update_user(conn, user_id, payload, actor)
                event_bus.publish("users_updated", {"user_id": user_id, "action": "updated"})
                self._send_json(200, updated)
                return

            m = re.fullmatch(r"/api/users/(\d+)/revoke-sessions", path)
            if m and method == "POST":
                actor = self._require_perm("can_manage_users")
                user_id = int(m.group(1))
                with db_session() as conn:
                    revoke_user_sessions(conn, user_id, actor)
                event_bus.publish("users_updated", {"user_id": user_id, "action": "revoked"})
                self._send_json(200, {"revoked": True})
                return

            # Dashboard & Settings
            if method == "GET" and path == "/api/dashboard":
                self._require_perm("can_view_reports")
                with db_session() as conn:
                    data = get_dashboard_stats(conn)
                self._send_json(200, data)
                return

            if method == "GET" and path == "/api/settings":
                self._current_user()
                with db_session() as conn:
                    data = get_settings(conn)
                self._send_json(200, data)
                return

            if method == "PUT" and path == "/api/settings":
                actor = self._require_perm("can_manage_settings")
                payload = self._read_json()
                with db_session() as conn:
                    res = update_settings(conn, payload)
                    log_audit(conn, actor, "SETTINGS_UPDATED", "shop_settings", "Updated shop configuration")
                event_bus.publish("settings_updated", {})
                self._send_json(200, res)
                return

            # Medicines
            if method == "GET" and path == "/api/medicines":
                self._require_perm("can_bill", "can_manage_inventory", "can_view_reports", any_of=True)
                with db_session() as conn:
                    data = list_medicines(
                        conn,
                        search=qstr("search", ""),
                        status=qstr("status", "all"),
                        category=qstr("category", ""),
                        sort=qstr("sort", "name"),
                        limit=qint("limit", 500, 1, 2000),
                        offset=qint("offset", 0, 0, 1_000_000),
                    )
                self._send_json(200, data)
                return

            if method == "POST" and path == "/api/medicines":
                actor = self._require_perm("can_manage_inventory")
                payload = self._read_json()
                with db_session() as conn:
                    med = create_medicine(conn, payload)
                    log_audit(conn, actor, "MEDICINE_ADDED", med["name"], f"Stock {med['stock']}, Rate {med['rate']}")
                event_bus.publish("inventory_updated", {"medicine_id": med["id"]})
                self._send_json(201, med)
                return

            if method == "POST" and path == "/api/medicines/seed":
                actor = self._require_perm("can_manage_inventory")
                with db_session() as conn:
                    res = seed_sample_data(conn)
                    log_audit(conn, actor, "SEED_SAMPLE", "medicines", f"Loaded {res['total_processed']} sample items")
                event_bus.publish("inventory_updated", {})
                self._send_json(200, res)
                return

            if method == "POST" and path == "/api/medicines/import/preview":
                self._require_perm("can_import_csv")
                content = self._read_uploaded_file()
                self._send_json(200, parse_biller_csv(content))
                return

            if method == "POST" and path == "/api/medicines/import/commit":
                actor = self._require_perm("can_import_csv")
                payload = self._read_json()
                rows = payload.get("rows") or []
                mode = str(payload.get("mode") or "upsert_add")
                if not isinstance(rows, list) or not rows:
                    raise ValidationError("No valid rows provided to import")
                with db_session() as conn:
                    res = commit_csv_import(conn, rows, mode=mode)
                    log_audit(
                        conn,
                        actor,
                        "CSV_IMPORTED",
                        f"{res['total_processed']} items",
                        f"Inserted {res['inserted']}, Updated {res['updated']} ({mode})",
                    )
                event_bus.publish("inventory_updated", res)
                self._send_json(200, res)
                return

            if method == "GET" and path == "/api/medicines/csv-template":
                self._send_bytes(
                    200,
                    CSV_TEMPLATE.encode("utf-8"),
                    "text/csv; charset=utf-8",
                    {"Content-Disposition": 'attachment; filename="medibook_biller_template.csv"'},
                )
                return

            if method == "GET" and path == "/api/medicines/export/csv":
                self._require_perm("can_import_csv", "can_manage_inventory", any_of=True)
                with db_session() as conn:
                    csv_data = export_medicines_csv(conn)
                self._send_bytes(
                    200,
                    csv_data.encode("utf-8"),
                    "text/csv; charset=utf-8",
                    {"Content-Disposition": 'attachment; filename="medibook_inventory_export.csv"'},
                )
                return

            m = re.fullmatch(r"/api/medicines/(\d+)/alternatives", path)
            if m and method == "GET":
                self._require_perm("can_bill", "can_manage_inventory", "can_view_reports", any_of=True)
                with db_session() as conn:
                    data = find_generic_alternatives(conn, int(m.group(1)))
                self._send_json(200, data)
                return

            m = re.fullmatch(r"/api/medicines/(\d+)", path)
            if m and method == "PUT":
                actor = self._require_perm("can_manage_inventory")
                med_id = int(m.group(1))
                payload = self._read_json()
                with db_session() as conn:
                    med = update_medicine(conn, med_id, payload)
                    log_audit(conn, actor, "MEDICINE_UPDATED", med["name"], f"Stock {med['stock']}, Rate {med['rate']}")
                event_bus.publish("inventory_updated", {"medicine_id": med["id"]})
                self._send_json(200, med)
                return

            if m and method == "DELETE":
                actor = self._require_perm("can_manage_inventory")
                med_id = int(m.group(1))
                with db_session() as conn:
                    delete_medicine(conn, med_id)
                    log_audit(conn, actor, "MEDICINE_DELETED", f"ID {med_id}", "Removed from shelf")
                event_bus.publish("inventory_updated", {"medicine_id": med_id})
                self._send_json(200, {"deleted": True})
                return

            # Bills
            if method == "GET" and path == "/api/bills":
                self._require_perm("can_view_reports", "can_bill", any_of=True)
                with db_session() as conn:
                    data = list_bills(
                        conn,
                        search=qstr("search", ""),
                        limit=qint("limit", 100, 1, 500),
                        offset=qint("offset", 0, 0, 1_000_000),
                    )
                self._send_json(200, data)
                return

            if method == "POST" and path == "/api/bills":
                actor = self._require_perm("can_bill")
                payload = self._read_json()
                with db_session() as conn:
                    bill = create_bill(conn, payload, actor=actor)
                    log_audit(
                        conn,
                        actor,
                        "BILL_CREATED",
                        bill["bill_no"],
                        f"Total {bill['total_amount']} ({bill['payment_mode']})",
                    )
                event_bus.publish("bills_updated", {"bill_id": bill["id"], "bill_no": bill["bill_no"]})
                event_bus.publish("inventory_updated", {})
                if bill["payment_mode"] == "UDHAAR":
                    event_bus.publish("udhaar_updated", {"customer_id": bill.get("customer_id")})
                self._send_json(201, bill)
                return

            m = re.fullmatch(r"/api/bills/(\d+)/void", path)
            if m and method == "POST":
                actor = self._require_perm("can_void_bills")
                bill_id = int(m.group(1))
                with db_session() as conn:
                    bill = void_bill(conn, bill_id, actor=actor)
                    log_audit(conn, actor, "BILL_VOIDED", bill["bill_no"], "Stock restored to shelf")
                event_bus.publish("bills_updated", {"bill_id": bill_id, "status": "VOID"})
                event_bus.publish("inventory_updated", {})
                event_bus.publish("udhaar_updated", {})
                self._send_json(200, bill)
                return

            m = re.fullmatch(r"/api/bills/(\d+)", path)
            if m and method == "GET":
                self._require_perm("can_bill", "can_view_reports", any_of=True)
                with db_session() as conn:
                    data = get_bill_detail(conn, int(m.group(1)))
                self._send_json(200, data)
                return

            # Customers & Udhaar Ledger
            if method == "GET" and path == "/api/customers":
                self._require_perm("can_bill", "can_view_reports", any_of=True)
                with db_session() as conn:
                    items = list_customers(conn, search=qstr("search", ""))
                self._send_json(200, {"items": items})
                return

            if method == "GET" and path == "/api/udhaar":
                self._require_perm("can_bill", "can_view_reports", any_of=True)
                only_pending = qstr("pending", "1") != "0"
                with db_session() as conn:
                    data = list_udhaar_accounts(conn, search=qstr("search", ""), only_pending=only_pending)
                self._send_json(200, data)
                return

            m = re.fullmatch(r"/api/udhaar/(\d+)", path)
            if m and method == "GET":
                self._require_perm("can_bill", "can_view_reports", any_of=True)
                with db_session() as conn:
                    data = get_udhaar_ledger(conn, int(m.group(1)))
                self._send_json(200, data)
                return

            m = re.fullmatch(r"/api/udhaar/(\d+)/collect", path)
            if m and method == "POST":
                actor = self._require_perm("can_bill")
                customer_id = int(m.group(1))
                payload = self._read_json()
                with db_session() as conn:
                    ledger = collect_udhaar_payment(conn, customer_id, payload, actor=actor)
                    log_audit(
                        conn,
                        actor,
                        "UDHAAR_COLLECTED",
                        ledger["customer"]["name"],
                        f"Collected via {payload.get('payment_mode', 'CASH')}",
                    )
                event_bus.publish("udhaar_updated", {"customer_id": customer_id})
                event_bus.publish("bills_updated", {})
                self._send_json(200, ledger)
                return

            # 1-Click SQLite Local Backup / Export
            if method == "GET" and path == "/api/backup/sqlite":
                actor = self._require_perm("can_manage_settings", "can_view_reports", "can_manage_users", any_of=True)
                stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                filename = f"medibook_backup_{stamp}.db"
                with tempfile.TemporaryDirectory() as tmpdir:
                    snap = create_sqlite_backup(Path(tmpdir) / filename)
                    raw = snap.read_bytes()
                with db_session() as conn:
                    log_audit(conn, actor, "DB_BACKUP_DOWNLOAD", filename, f"{len(raw)} bytes")
                self._send_bytes(
                    200,
                    raw,
                    "application/x-sqlite3",
                    {
                        "Content-Disposition": f'attachment; filename="{filename}"',
                        "Cache-Control": "no-store",
                    },
                )
                return

            if method == "POST" and path == "/api/backup/local":
                actor = self._require_perm("can_manage_settings", "can_view_reports", "can_manage_users", any_of=True)
                payload = self._read_json()
                target_dir_raw = str(payload.get("target_dir") or "").strip()
                dest_dir = Path(target_dir_raw) if target_dir_raw else get_backup_dir()
                stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                filename = f"medibook_backup_{stamp}.db"
                snap = create_sqlite_backup(dest_dir / filename)
                size_bytes = snap.stat().st_size
                with db_session() as conn:
                    log_audit(conn, actor, "DB_BACKUP_LOCAL", str(snap), f"{size_bytes} bytes")
                self._send_json(200, {"backup_path": str(snap), "filename": filename, "size_bytes": size_bytes})
                return

            raise HttpError(404, f"Endpoint not found: {method} {path}")
        except Exception as exc:
            self._handle_exception(exc)

    def _serve_sse(self, user: dict[str, Any]) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        q = event_bus.subscribe()
        try:
            hello = f"event: connected\ndata: {json.dumps({'user': user['username']})}\n\n".encode("utf-8")
            self.wfile.write(hello)
            self.wfile.flush()
            while True:
                try:
                    msg = q.get(timeout=20.0)
                    self.wfile.write(msg.encode("utf-8"))
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            event_bus.unsubscribe(q)
