"""Automated tests for MediBook pure-stdlib server, RBAC, CSV import, and billing."""

from __future__ import annotations

import http.client
import json
import os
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
from app.services import parse_expiry_date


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

        ctype = resp.getheader("Content-Type") or ""
        if "application/json" in ctype and raw:
            return resp.status, json.loads(raw.decode("utf-8"))
        return resp.status, raw.decode("utf-8", errors="replace")

    def get(self, path: str, params: dict[str, Any] | None = None) -> tuple[int, Any]:
        return self.request("GET", path, params=params)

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

    def test_expiry_date_normalization(self) -> None:
        self.assertEqual(parse_expiry_date("2027-08-15"), "2027-08-15")
        self.assertEqual(parse_expiry_date("15-08-2027"), "2027-08-15")
        self.assertEqual(parse_expiry_date("08/2027"), "2027-08-31")
        self.assertEqual(parse_expiry_date("Feb-2028"), "2028-02-29")
        with self.assertRaises(ValueError):
            parse_expiry_date("not-a-date")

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

        # Grant can_manage_inventory dynamically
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

        # Last active admin protection
        _, users_payload = self.admin_client.get("/api/users")
        admin_user = [u for u in users_payload["users"] if u["username"] == "admin"][0]
        self.assertEqual(
            self.admin_client.put(f"/api/users/{admin_user['id']}", {"is_active": False})[0],
            400,
        )

        # Suspending Priya revokes her session immediately
        self.assertEqual(self.admin_client.put(f"/api/users/{biller_id}", {"is_active": False})[0], 200)
        self.assertEqual(biller_client.get("/api/auth/me")[0], 401)

        _, users_after = self.admin_client.get("/api/users")
        actions = {l["action"] for l in users_after["audit_logs"]}
        self.assertIn("SETUP_ADMIN", actions)
        self.assertIn("USER_CREATED", actions)
        self.assertIn("USER_UPDATED", actions)

    def test_medicine_crud_and_generic_substitutes(self) -> None:
        future_exp = (date.today() + timedelta(days=365)).isoformat()
        soon_exp = (date.today() + timedelta(days=15)).isoformat()
        past_exp = (date.today() - timedelta(days=5)).isoformat()

        c1, m1 = self.admin_client.post("/api/medicines", {
            "name": "Dolo 650",
            "generic_name": "Paracetamol 650mg",
            "rate": 32.0,
            "stock": 50,
            "expiry_date": future_exp,
            "rack_location": "A-01",
        })
        self.assertEqual(c1, 201)
        self.assertEqual(m1["expiry_status"], "valid")

        c2, m2 = self.admin_client.post("/api/medicines", {
            "name": "Crocin 650",
            "generic_name": "Paracetamol 650mg",
            "rate": 28.0,
            "stock": 20,
            "expiry_date": soon_exp,
        })
        self.assertEqual(c2, 201)
        self.assertEqual(m2["expiry_status"], "expiring_soon")

        c3, m3 = self.admin_client.post("/api/medicines", {
            "name": "Old Med",
            "generic_name": "Ascorbic Acid",
            "rate": 10.0,
            "stock": 5,
            "expiry_date": past_exp,
        })
        self.assertEqual(c3, 201)
        self.assertEqual(m3["expiry_status"], "expired")

        sc, search = self.admin_client.get("/api/medicines", params={"search": "Paracetamol"})
        self.assertEqual(sc, 200)
        self.assertEqual(search["total"], 2)

        ac, alts = self.admin_client.get(f"/api/medicines/{m1['id']}/alternatives")
        self.assertEqual(ac, 200)
        self.assertEqual(len(alts["alternatives"]), 1)
        self.assertEqual(alts["alternatives"][0]["name"], "Crocin 650")

        uc, upd = self.admin_client.put(f"/api/medicines/{m1['id']}", {"rate": 34.5})
        self.assertEqual(uc, 200)
        self.assertEqual(upd["rate"], 34.5)

        dc, _ = self.admin_client.delete(f"/api/medicines/{m3['id']}")
        self.assertEqual(dc, 200)

    def test_csv_biller_import_and_upsert(self) -> None:
        sample_csv = Path(__file__).resolve().parent.parent / "sample_biller_import.csv"
        csv_bytes = sample_csv.read_bytes()

        code, pdata = self.admin_client.upload_csv("/api/medicines/import/preview", "sample.csv", csv_bytes)
        self.assertEqual(code, 200)
        self.assertEqual(pdata["valid_count"], 8)
        self.assertEqual(pdata["error_count"], 0)

        c1, res1 = self.admin_client.post(
            "/api/medicines/import/commit",
            {"rows": pdata["valid_rows"], "mode": "upsert_add"},
        )
        self.assertEqual(c1, 200)
        self.assertEqual(res1["inserted"], 8)

        c2, res2 = self.admin_client.post(
            "/api/medicines/import/commit",
            {"rows": pdata["valid_rows"][:1], "mode": "upsert_add"},
        )
        self.assertEqual(c2, 200)
        self.assertEqual(res2["updated"], 1)

        _, dolo_list = self.admin_client.get("/api/medicines", params={"search": "Dolo 650"})
        self.assertEqual(dolo_list["items"][0]["stock"], 240)

    def test_billing_deducts_stock_blocks_expired_and_void_restores(self) -> None:
        future_exp = (date.today() + timedelta(days=200)).isoformat()
        past_exp = (date.today() - timedelta(days=2)).isoformat()

        _, valid_med = self.admin_client.post("/api/medicines", {
            "name": "Pan-D",
            "generic_name": "Pantoprazole",
            "rate": 100.0,
            "gst_percent": 12.0,
            "stock": 10,
            "expiry_date": future_exp,
        })
        _, expired_med = self.admin_client.post("/api/medicines", {
            "name": "ExpiredTab",
            "generic_name": "None",
            "rate": 50.0,
            "stock": 10,
            "expiry_date": past_exp,
        })

        c_exp, bad_bill = self.admin_client.post("/api/bills", {
            "items": [{"medicine_id": expired_med["id"], "qty": 1}],
        })
        self.assertEqual(c_exp, 400)
        self.assertIn("expired", bad_bill["detail"].lower())

        c_over, _ = self.admin_client.post("/api/bills", {
            "items": [{"medicine_id": valid_med["id"], "qty": 99}],
        })
        self.assertEqual(c_over, 400)

        c_ok, bill = self.admin_client.post("/api/bills", {
            "customer_name": "Rohan Sharma",
            "payment_mode": "UPI",
            "discount_percent": 10,
            "tax_inclusive": True,
            "items": [{"medicine_id": valid_med["id"], "qty": 3}],
        })
        self.assertEqual(c_ok, 201)
        self.assertEqual(bill["subtotal"], 300.0)
        self.assertEqual(bill["discount_amount"], 30.0)
        self.assertEqual(bill["total_amount"], 270.0)
        self.assertEqual(bill["created_by_username"], "admin")

        _, after_med = self.admin_client.get("/api/medicines", params={"search": "Pan-D"})
        self.assertEqual(after_med["items"][0]["stock"], 7)

        vc, voided = self.admin_client.post(f"/api/bills/{bill['id']}/void")
        self.assertEqual(vc, 200)
        self.assertEqual(voided["status"], "VOID")
        _, restored_med = self.admin_client.get("/api/medicines", params={"search": "Pan-D"})
        self.assertEqual(restored_med["items"][0]["stock"], 10)

    def test_dashboard_and_csv_endpoints(self) -> None:
        self.admin_client.post("/api/medicines/seed")
        dc, dash = self.admin_client.get("/api/dashboard")
        self.assertEqual(dc, 200)
        self.assertGreaterEqual(dash["inventory"]["total_medicines"], 14)

        tc, tpl = self.admin_client.get("/api/medicines/csv-template")
        self.assertEqual(tc, 200)
        self.assertIn("Dolo 650", tpl)

        ec, exp = self.admin_client.get("/api/medicines/export/csv")
        self.assertEqual(ec, 200)
        self.assertIn("Paracetamol 650mg", exp)

        uc, ui = self.admin_client.get("/")
        self.assertEqual(uc, 200)
        self.assertIn("MediBook", ui)


if __name__ == "__main__":
    unittest.main()
