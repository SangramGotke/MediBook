"""Automated tests for MediBook integer-paise accounting, Udhaar ledger, RBAC, and backups."""

from __future__ import annotations

import http.client
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from datetime import date, timedelta
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from app.db import init_db
from app.server import MediBookHTTPServer
from app.services import parse_expiry_date, to_paise


class SimpleClient:
    """Lightweight stdlib HTTP client with cookie jar for testing MediBookHTTPServer."""

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self.cookies: dict[str, str] = {}

    def request(
        self,
        method: str,
        path: str,
        json_body: Any = None,
        params: dict[str, Any] | None = None,
        raw_body: bytes | None = None,
        headers: dict[str, str] | None = None,
        binary: bool = False,
    ) -> tuple[int, Any]:
        if params:
            path = f"{path}?{urlencode(params)}"
        req_headers = dict(headers or {})
        if self.cookies:
            req_headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())

        body_bytes: bytes | None = raw_body
        if json_body is not None:
            body_bytes = json.dumps(json_body).encode("utf-8")
            req_headers["Content-Type"] = "application/json"

        conn = http.client.HTTPConnection(self.host, self.port, timeout=10)
        conn.request(method, path, body=body_bytes, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read()
        for hdr_name, hdr_val in resp.getheaders():
            if hdr_name.lower() == "set-cookie":
                c = SimpleCookie()
                c.load(hdr_val)
                for k, morsel in c.items():
                    if morsel.value == "":
                        self.cookies.pop(k, None)
                    else:
                        self.cookies[k] = morsel.value
        conn.close()

        if binary:
            return resp.status, raw
        ctype = resp.getheader("Content-Type") or ""
        if "application/json" in ctype and raw:
            return resp.status, json.loads(raw.decode("utf-8"))
        return resp.status, raw.decode("utf-8", errors="replace")

    def get(self, path: str, params: dict[str, Any] | None = None, binary: bool = False) -> tuple[int, Any]:
        return self.request("GET", path, params=params, binary=binary)

    def post(self, path: str, json_body: Any = None) -> tuple[int, Any]:
        return self.request("POST", path, json_body=json_body)

    def put(self, path: str, json_body: Any = None) -> tuple[int, Any]:
        return self.request("PUT", path, json_body=json_body)

    def delete(self, path: str) -> tuple[int, Any]:
        return self.request("DELETE", path)

    def upload_csv(self, path: str, filename: str, content: bytes) -> tuple[int, Any]:
        boundary = "----MediBookTestBoundary7MA4YWxkTrZu0gW"
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: text/csv\r\n\r\n"
        ).encode("utf-8") + content + f"\r\n--{boundary}--\r\n".encode("utf-8")
        return self.request(
            "POST",
            path,
            raw_body=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )


class MediBookTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test_medibook.db"
        os.environ["MEDIBOOK_DB_PATH"] = str(self.db_path)
        init_db(self.db_path)

        self.server = MediBookHTTPServer(("127.0.0.1", 0))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

        self.admin_client = SimpleClient("127.0.0.1", self.port)

        code, st = self.admin_client.get("/api/auth/status")
        self.assertEqual(code, 200)
        self.assertTrue(st["needs_setup"])
        code, setup_res = self.admin_client.post("/api/auth/setup", {
            "full_name": "Store Admin",
            "username": "admin",
            "password": "admin123",
        })
        self.assertEqual(code, 201)
        self.admin_token = setup_res["token"]

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        os.environ.pop("MEDIBOOK_DB_PATH", None)
        self._tmp.cleanup()

    def test_expiry_and_paise_precision(self) -> None:
        self.assertEqual(parse_expiry_date("2027-08-15"), "2027-08-15")
        self.assertEqual(parse_expiry_date("15-08-2027"), "2027-08-15")
        self.assertEqual(parse_expiry_date("08/2027"), "2027-08-31")
        self.assertEqual(parse_expiry_date("Feb-2028"), "2028-02-29")
        with self.assertRaises(ValueError):
            parse_expiry_date("not-a-date")

        self.assertEqual(to_paise("19.99"), 1999)
        self.assertEqual(to_paise(0.1) + to_paise(0.2), 30)

    def test_rbac_user_designer_privileges_and_enforcement(self) -> None:
        anon = SimpleClient("127.0.0.1", self.port)
        self.assertEqual(anon.get("/api/medicines")[0], 401)

        code, biller_user = self.admin_client.post("/api/users", {
            "full_name": "Priya Cashier",
            "username": "priya",
            "password": "pin9999",
            "role": "biller",
        })
        self.assertEqual(code, 201)
        biller_id = biller_user["id"]

        biller_client = SimpleClient("127.0.0.1", self.port)
        self.assertEqual(
            biller_client.post("/api/auth/login", {"username": "priya", "password": "pin9999"})[0],
            200,
        )

        future_exp = (date.today() + timedelta(days=300)).isoformat()
        self.assertEqual(
            biller_client.post("/api/medicines", {
                "name": "TestMed", "rate": 10, "stock": 5, "expiry_date": future_exp,
            })[0],
            403,
        )
        self.assertEqual(biller_client.get("/api/users")[0], 403)
        self.assertEqual(biller_client.put("/api/settings", {"shop_name": "Hacked"})[0], 403)

        code, upd = self.admin_client.put(f"/api/users/{biller_id}", {
            "role": "biller",
            "permissions": {"can_manage_inventory": True},
        })
        self.assertEqual(code, 200)
        self.assertTrue(upd["permissions"]["can_manage_inventory"])

        self.assertEqual(
            biller_client.post("/api/medicines", {
                "name": "Cetirizine 10",
                "generic_name": "Cetirizine",
                "rate": 20.0,
                "stock": 25,
                "expiry_date": future_exp,
            })[0],
            201,
        )

        _, users_payload = self.admin_client.get("/api/users")
        admin_user = [u for u in users_payload["users"] if u["username"] == "admin"][0]
        self.assertEqual(
            self.admin_client.put(f"/api/users/{admin_user['id']}", {"is_active": False})[0],
            400,
        )

        self.assertEqual(self.admin_client.put(f"/api/users/{biller_id}", {"is_active": False})[0], 200)
        self.assertEqual(biller_client.get("/api/auth/me")[0], 401)

    def test_cash_upi_udhaar_billing_settlement_and_void(self) -> None:
        future_exp = (date.today() + timedelta(days=200)).isoformat()
        past_exp = (date.today() - timedelta(days=2)).isoformat()

        _, med = self.admin_client.post("/api/medicines", {
            "name": "Pan-D",
            "generic_name": "Pantoprazole",
            "rate": 19.99,
            "gst_percent": 12.0,
            "stock": 20,
            "expiry_date": future_exp,
        })
        self.assertEqual(med["rate_paise"], 1999)

        _, expired_med = self.admin_client.post("/api/medicines", {
            "name": "ExpiredTab",
            "generic_name": "None",
            "rate": 50.0,
            "stock": 10,
            "expiry_date": past_exp,
        })

        # Expired blocked & invalid payment mode blocked & anonymous Udhaar blocked
        self.assertEqual(
            self.admin_client.post("/api/bills", {
                "payment_mode": "CASH",
                "items": [{"medicine_id": expired_med["id"], "qty": 1}],
            })[0],
            400,
        )
        self.assertEqual(
            self.admin_client.post("/api/bills", {
                "payment_mode": "CARD",
                "items": [{"medicine_id": med["id"], "qty": 1}],
            })[0],
            400,
        )
        self.assertEqual(
            self.admin_client.post("/api/bills", {
                "payment_mode": "UDHAAR",
                "items": [{"medicine_id": med["id"], "qty": 1}],
            })[0],
            400,
        )

        # 1. CASH bill with integer paise precision (19.99 * 3 = 59.97 -> 5997 paise)
        c_cash, cash_bill = self.admin_client.post("/api/bills", {
            "customer_name": "Walk-in Customer",
            "payment_mode": "CASH",
            "items": [{"medicine_id": med["id"], "qty": 3}],
        })
        self.assertEqual(c_cash, 201)
        self.assertEqual(cash_bill["total_paise"], 5997)
        self.assertEqual(cash_bill["paid_paise"], 5997)
        self.assertEqual(cash_bill["balance_paise"], 0)

        # 2. UPI bill with inline rate override (rate 25.00 * 2 = 5000 paise)
        c_upi, upi_bill = self.admin_client.post("/api/bills", {
            "customer_name": "Meena Bai",
            "payment_mode": "UPI",
            "items": [{"medicine_id": med["id"], "qty": 2, "rate": 25.00}],
        })
        self.assertEqual(c_upi, 201)
        self.assertEqual(upi_bill["total_paise"], 5000)

        # 3. UDHAAR bill -> creates/updates customer balance
        c_udh, udh_bill = self.admin_client.post("/api/bills", {
            "customer_name": "Ramesh Kisan",
            "customer_phone": "9876543210",
            "payment_mode": "UDHAAR",
            "items": [{"medicine_id": med["id"], "qty": 5}],
        })
        self.assertEqual(c_udh, 201)
        self.assertEqual(udh_bill["total_paise"], 9995)
        self.assertEqual(udh_bill["paid_paise"], 0)
        self.assertEqual(udh_bill["balance_paise"], 9995)

        _, udh_list = self.admin_client.get("/api/udhaar")
        self.assertEqual(udh_list["total_pending_paise"], 9995)
        cust_id = udh_list["items"][0]["id"]

        # 4. Partial Udhaar payment collection in CASH (₹40.00 = 4000 paise)
        c_col, ledger = self.admin_client.post(f"/api/udhaar/{cust_id}/collect", {
            "amount": 40.00,
            "payment_mode": "CASH",
            "notes": "Part payment",
        })
        self.assertEqual(c_col, 200)
        self.assertEqual(ledger["customer"]["balance_paise"], 5995)

        # 5. Dashboard reflects Cash (5997 + 4000) + UPI (5000) = 14997 paise
        _, dash = self.admin_client.get("/api/dashboard")
        self.assertEqual(dash["sales"]["today_collection_paise"], 14997)
        self.assertEqual(dash["udhaar"]["pending_paise"], 5995)

        # 6. Voiding the Udhaar bill reverses remaining 5995 paise and restores 5 stock
        c_void, voided = self.admin_client.post(f"/api/bills/{udh_bill['id']}/void")
        self.assertEqual(c_void, 200)
        self.assertEqual(voided["status"], "VOID")
        _, udh_after = self.admin_client.get("/api/udhaar")
        self.assertEqual(udh_after["total_pending_paise"], 0)
        _, med_after = self.admin_client.get("/api/medicines", params={"search": "Pan-D"})
        self.assertEqual(med_after["items"][0]["stock"], 15)  # 20 - 3 - 2 - 5 + 5

    def test_csv_biller_import_and_sqlite_backup(self) -> None:
        sample_csv = Path(__file__).resolve().parent.parent / "sample_biller_import.csv"
        code, pdata = self.admin_client.upload_csv("/api/medicines/import/preview", "sample.csv", sample_csv.read_bytes())
        self.assertEqual(code, 200)
        self.assertEqual(pdata["valid_count"], 8)

        c1, res1 = self.admin_client.post(
            "/api/medicines/import/commit",
            {"rows": pdata["valid_rows"], "mode": "upsert_add"},
        )
        self.assertEqual(c1, 200)
        self.assertEqual(res1["inserted"], 8)

        # 1-Click SQLite Download Backup & integrity check
        bc, db_bytes = self.admin_client.get("/api/backup/sqlite", binary=True)
        self.assertEqual(bc, 200)
        self.assertTrue(db_bytes.startswith(b"SQLite format 3\x00"))
        snap_path = Path(self._tmp.name) / "downloaded_backup.db"
        snap_path.write_bytes(db_bytes)
        chk_conn = sqlite3.connect(str(snap_path))
        try:
            self.assertEqual(chk_conn.execute("PRAGMA integrity_check;").fetchone()[0], "ok")
            med_count = chk_conn.execute("SELECT COUNT(*) FROM medicines").fetchone()[0]
            self.assertEqual(med_count, 8)
        finally:
            chk_conn.close()

        # Local backup folder save
        lc, local_res = self.admin_client.post("/api/backup/local", {})
        self.assertEqual(lc, 200)
        self.assertTrue(Path(local_res["backup_path"]).exists())

        # Offline UI has zero external URLs
        _, html = self.admin_client.get("/")
        self.assertNotIn("https://", html)
        self.assertNotIn("http://", html)


if __name__ == "__main__":
    unittest.main()
