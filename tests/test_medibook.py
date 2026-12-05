"""Automated tests for MediBook offline desktop assistant, RBAC, and billing."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from app.db import init_db
from app.main import app
from app.services import parse_expiry_date


class MediBookTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test_medibook.db"
        os.environ["MEDIBOOK_DB_PATH"] = str(self.db_path)
        init_db(self.db_path)
        self.admin_client = TestClient(app)

        # Verify first-run setup flow
        st = self.admin_client.get("/api/auth/status").json()
        self.assertTrue(st["needs_setup"])
        setup_res = self.admin_client.post("/api/auth/setup", json={
            "full_name": "Store Admin",
            "username": "admin",
            "password": "admin123",
        })
        self.assertEqual(setup_res.status_code, 201)
        self.admin_token = setup_res.json()["token"]

    def tearDown(self) -> None:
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
        # Unauthenticated client blocked
        anon = TestClient(app)
        self.assertEqual(anon.get("/api/medicines").status_code, 401)

        # Create a Biller user
        biller_res = self.admin_client.post("/api/users", json={
            "full_name": "Priya Cashier",
            "username": "priya",
            "password": "pin9999",
            "role": "biller",
        })
        self.assertEqual(biller_res.status_code, 201)
        biller_id = biller_res.json()["id"]

        # Sign in as Biller on separate client
        biller_client = TestClient(app)
        login = biller_client.post("/api/auth/login", json={
            "username": "priya",
            "password": "pin9999",
        })
        self.assertEqual(login.status_code, 200)

        # Biller cannot add medicines, import CSV, manage users, or update settings
        future_exp = (date.today() + timedelta(days=300)).isoformat()
        self.assertEqual(
            biller_client.post("/api/medicines", json={
                "name": "TestMed", "rate": 10, "stock": 5, "expiry_date": future_exp,
            }).status_code,
            403,
        )
        self.assertEqual(biller_client.get("/api/users").status_code, 403)
        self.assertEqual(
            biller_client.put("/api/settings", json={"shop_name": "Hacked"}).status_code,
            403,
        )

        # Admin designs custom privilege for Priya: grant can_manage_inventory
        upd = self.admin_client.put(f"/api/users/{biller_id}", json={
            "role": "biller",
            "permissions": {"can_manage_inventory": True},
        })
        self.assertEqual(upd.status_code, 200)
        self.assertTrue(upd.json()["permissions"]["can_manage_inventory"])

        # Priya immediately gains inventory creation ability
        med_add = biller_client.post("/api/medicines", json={
            "name": "Cetirizine 10",
            "generic_name": "Cetirizine",
            "rate": 20.0,
            "stock": 25,
            "expiry_date": future_exp,
        })
        self.assertEqual(med_add.status_code, 201)

        # Cannot demote or suspend the last active Admin
        users_payload = self.admin_client.get("/api/users").json()
        admin_user = [u for u in users_payload["users"] if u["username"] == "admin"][0]
        self.assertEqual(
            self.admin_client.put(f"/api/users/{admin_user['id']}", json={"is_active": False}).status_code,
            400,
        )

        # Suspending Priya revokes her active session immediately
        susp = self.admin_client.put(f"/api/users/{biller_id}", json={"is_active": False})
        self.assertEqual(susp.status_code, 200)
        self.assertEqual(biller_client.get("/api/auth/me").status_code, 401)

        # Audit logs recorded actions
        logs = self.admin_client.get("/api/users").json()["audit_logs"]
        actions = {l["action"] for l in logs}
        self.assertIn("SETUP_ADMIN", actions)
        self.assertIn("USER_CREATED", actions)
        self.assertIn("USER_UPDATED", actions)

    def test_medicine_crud_and_generic_substitutes(self) -> None:
        future_exp = (date.today() + timedelta(days=365)).isoformat()
        soon_exp = (date.today() + timedelta(days=15)).isoformat()
        past_exp = (date.today() - timedelta(days=5)).isoformat()

        r1 = self.admin_client.post("/api/medicines", json={
            "name": "Dolo 650",
            "generic_name": "Paracetamol 650mg",
            "rate": 32.0,
            "stock": 50,
            "expiry_date": future_exp,
            "rack_location": "A-01",
        })
        self.assertEqual(r1.status_code, 201)
        m1 = r1.json()
        self.assertEqual(m1["expiry_status"], "valid")

        r2 = self.admin_client.post("/api/medicines", json={
            "name": "Crocin 650",
            "generic_name": "Paracetamol 650mg",
            "rate": 28.0,
            "stock": 20,
            "expiry_date": soon_exp,
        })
        self.assertEqual(r2.status_code, 201)
        self.assertEqual(r2.json()["expiry_status"], "expiring_soon")

        r3 = self.admin_client.post("/api/medicines", json={
            "name": "Old Med",
            "generic_name": "Ascorbic Acid",
            "rate": 10.0,
            "stock": 5,
            "expiry_date": past_exp,
        })
        self.assertEqual(r3.status_code, 201)
        self.assertEqual(r3.json()["expiry_status"], "expired")

        search = self.admin_client.get("/api/medicines", params={"search": "Paracetamol"})
        self.assertEqual(search.status_code, 200)
        self.assertEqual(search.json()["total"], 2)

        alts = self.admin_client.get(f"/api/medicines/{m1['id']}/alternatives")
        self.assertEqual(alts.status_code, 200)
        self.assertEqual(len(alts.json()["alternatives"]), 1)
        self.assertEqual(alts.json()["alternatives"][0]["name"], "Crocin 650")

        upd = self.admin_client.put(f"/api/medicines/{m1['id']}", json={"rate": 34.5})
        self.assertEqual(upd.status_code, 200)
        self.assertEqual(upd.json()["rate"], 34.5)

        dlt = self.admin_client.delete(f"/api/medicines/{r3.json()['id']}")
        self.assertEqual(dlt.status_code, 200)

    def test_csv_biller_import_and_upsert(self) -> None:
        sample_csv = Path(__file__).resolve().parent.parent / "sample_biller_import.csv"
        csv_bytes = sample_csv.read_bytes()

        prev = self.admin_client.post(
            "/api/medicines/import/preview",
            files={"file": ("sample.csv", csv_bytes, "text/csv")},
        )
        self.assertEqual(prev.status_code, 200)
        pdata = prev.json()
        self.assertEqual(pdata["valid_count"], 8)
        self.assertEqual(pdata["error_count"], 0)

        commit = self.admin_client.post(
            "/api/medicines/import/commit",
            json={"rows": pdata["valid_rows"], "mode": "upsert_add"},
        )
        self.assertEqual(commit.status_code, 200)
        self.assertEqual(commit.json()["inserted"], 8)

        commit2 = self.admin_client.post(
            "/api/medicines/import/commit",
            json={"rows": pdata["valid_rows"][:1], "mode": "upsert_add"},
        )
        self.assertEqual(commit2.status_code, 200)
        self.assertEqual(commit2.json()["updated"], 1)

        dolo = self.admin_client.get("/api/medicines", params={"search": "Dolo 650"}).json()["items"][0]
        self.assertEqual(dolo["stock"], 240)

    def test_billing_deducts_stock_blocks_expired_and_void_restores(self) -> None:
        future_exp = (date.today() + timedelta(days=200)).isoformat()
        past_exp = (date.today() - timedelta(days=2)).isoformat()

        valid_med = self.admin_client.post("/api/medicines", json={
            "name": "Pan-D",
            "generic_name": "Pantoprazole",
            "rate": 100.0,
            "gst_percent": 12.0,
            "stock": 10,
            "expiry_date": future_exp,
        }).json()

        expired_med = self.admin_client.post("/api/medicines", json={
            "name": "ExpiredTab",
            "generic_name": "None",
            "rate": 50.0,
            "stock": 10,
            "expiry_date": past_exp,
        }).json()

        bad_bill = self.admin_client.post("/api/bills", json={
            "items": [{"medicine_id": expired_med["id"], "qty": 1}],
        })
        self.assertEqual(bad_bill.status_code, 400)
        self.assertIn("expired", bad_bill.json()["detail"].lower())

        over_bill = self.admin_client.post("/api/bills", json={
            "items": [{"medicine_id": valid_med["id"], "qty": 99}],
        })
        self.assertEqual(over_bill.status_code, 400)

        bill_res = self.admin_client.post("/api/bills", json={
            "customer_name": "Rohan Sharma",
            "payment_mode": "UPI",
            "discount_percent": 10,
            "tax_inclusive": True,
            "items": [{"medicine_id": valid_med["id"], "qty": 3}],
        })
        self.assertEqual(bill_res.status_code, 201)
        bill = bill_res.json()
        self.assertEqual(bill["subtotal"], 300.0)
        self.assertEqual(bill["discount_amount"], 30.0)
        self.assertEqual(bill["total_amount"], 270.0)
        self.assertEqual(bill["created_by_username"], "admin")

        after_med = self.admin_client.get("/api/medicines", params={"search": "Pan-D"}).json()["items"][0]
        self.assertEqual(after_med["stock"], 7)

        void_res = self.admin_client.post(f"/api/bills/{bill['id']}/void")
        self.assertEqual(void_res.status_code, 200)
        self.assertEqual(void_res.json()["status"], "VOID")
        restored_med = self.admin_client.get("/api/medicines", params={"search": "Pan-D"}).json()["items"][0]
        self.assertEqual(restored_med["stock"], 10)

    def test_dashboard_and_csv_endpoints(self) -> None:
        self.admin_client.post("/api/medicines/seed")
        dash = self.admin_client.get("/api/dashboard")
        self.assertEqual(dash.status_code, 200)
        self.assertGreaterEqual(dash.json()["inventory"]["total_medicines"], 14)

        tpl = self.admin_client.get("/api/medicines/csv-template")
        self.assertEqual(tpl.status_code, 200)
        self.assertIn("Dolo 650", tpl.text)

        exp = self.admin_client.get("/api/medicines/export/csv")
        self.assertEqual(exp.status_code, 200)
        self.assertIn("Paracetamol 650mg", exp.text)

        ui = self.admin_client.get("/")
        self.assertEqual(ui.status_code, 200)
        self.assertIn("MediBook", ui.text)


if __name__ == "__main__":
    unittest.main()
