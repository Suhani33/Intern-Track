import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import create_app
from app.models import db, User


class InternTrackApiTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        db_path = os.path.join(self.tmpdir.name, "test.db")
        upload_dir = os.path.join(self.tmpdir.name, "uploads")
        self.app = create_app({
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_path}",
            "UPLOAD_FOLDER": upload_dir,
            "JWT_SECRET_KEY": "test-jwt-secret-with-at-least-32-bytes-length",
            "SECRET_KEY": "test-secret-key-with-at-least-32-bytes-length",
        })
        self.client = self.app.test_client()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()
        self.tmpdir.cleanup()

    def _login(self, email, password):
        res = self.client.post("/api/auth/login", json={"email": email, "password": password})
        self.assertEqual(res.status_code, 200, res.get_json())
        return res.get_json()["access_token"]

    def test_health_check(self):
        res = self.client.get("/api/health")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json()["status"], "ok")

    def test_register_rejects_admin_and_completes_student_flow(self):
        # Admin self-registration must be blocked
        bad_res = self.client.post("/api/auth/register", json={
            "email": "attacker@example.com",
            "password": "Password123!",
            "role": "admin",
        })
        self.assertEqual(bad_res.status_code, 400)

        with patch("app.routes.auth.send_email", return_value=True):
            reg = self.client.post("/api/auth/register", json={
                "email": "newstudent@nie.ac.in",
                "password": "Password123!",
                "role": "student",
                "full_name": "Test Student",
                "college": "NIE Mysuru",
                "branch": "CSE",
                "year": "3rd Year",
                "skills": ["Python", "React"],
            })
            self.assertEqual(reg.status_code, 201, reg.get_json())

        with self.app.app_context():
            u = User.query.filter_by(email="newstudent@nie.ac.in").first()
            otp = u.otp_code

        ver = self.client.post("/api/auth/verify-otp", json={
            "email": "newstudent@nie.ac.in",
            "otp": otp,
        })
        self.assertEqual(ver.status_code, 200, ver.get_json())

        token = self._login("newstudent@nie.ac.in", "Password123!")
        headers = {"Authorization": f"Bearer {token}"}

        prof_get = self.client.get("/api/auth/profile", headers=headers)
        self.assertEqual(prof_get.status_code, 200)
        self.assertEqual(prof_get.get_json()["skills"], ["Python", "React"])
        self.assertEqual(prof_get.get_json()["year"], "3rd Year")

        prof_put = self.client.put("/api/auth/profile", headers=headers, json={
            "full_name": "Test Student Updated",
            "college": "NIE Mysuru",
            "branch": "ISE",
            "year": "4th Year",
            "skills": ["Python", "Flask", "Docker"],
        })
        self.assertEqual(prof_put.status_code, 200)
        self.assertEqual(prof_put.get_json()["skills"], ["Python", "Flask", "Docker"])
        self.assertEqual(prof_put.get_json()["year"], "4th Year")

    def test_forgot_and_reset_password(self):
        with patch("app.services.email_service.send_email", return_value=True):
            fp = self.client.post("/api/auth/forgot-password", json={"email": "suhani@nie.ac.in"})
            self.assertEqual(fp.status_code, 200)

        with self.app.app_context():
            u = User.query.filter_by(email="suhani@nie.ac.in").first()
            otp = u.otp_code
            self.assertIsNotNone(otp)

        rp = self.client.post("/api/auth/reset-password", json={
            "email": "suhani@nie.ac.in",
            "otp": otp,
            "new_password": "NewPassword@123",
        })
        self.assertEqual(rp.status_code, 200, rp.get_json())
        self._login("suhani@nie.ac.in", "NewPassword@123")

    def test_student_apply_withdraw_notifications_and_hr_idor_guard(self):
        student_token = self._login("suhani@nie.ac.in", "Admin@123")
        s_headers = {"Authorization": f"Bearer {student_token}"}

        comps = self.client.get("/api/student/companies").get_json()
        self.assertGreaterEqual(len(comps), 18)
        zomato = next(c for c in comps if c["name"] == "Zomato")
        zomato_detail = self.client.get(f"/api/student/companies/{zomato['id']}").get_json()
        self.assertIn("applicant_count", zomato_detail["internships"][0])

        intern_id = zomato_detail["internships"][0]["id"]
        pdf_bytes = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"
        with patch("app.services.email_service.send_email", return_value=True):
            apply_res = self.client.post(
                f"/api/student/internships/{intern_id}/apply",
                headers=s_headers,
                data={
                    "resume": (io.BytesIO(pdf_bytes), "resume.pdf"),
                    "answers": json.dumps({
                        "projects_and_achievements": "Built React + Flask portal",
                        "why_hire_you": "Strong React skills",
                    }),
                },
                content_type="multipart/form-data",
            )
        self.assertEqual(apply_res.status_code, 201, apply_res.get_json())
        app_id = apply_res.get_json()["application_id"]

        apps = self.client.get("/api/student/applications", headers=s_headers).get_json()
        created = next(a for a in apps if a["id"] == app_id)
        self.assertTrue(created["role"])
        self.assertTrue(created["applied_at"])
        self.assertTrue(created["history"][0]["updated_at"])

        # Uploaded resume is downloadable via /api/uploads/<filename>
        dl = self.client.get(f"/api/uploads/{created['resume_path']}")
        self.assertEqual(dl.status_code, 200)
        dl.close()

        # Different HR user cannot modify Zomato's application
        with patch("app.routes.auth.send_email", return_value=True):
            self.client.post("/api/auth/register", json={
                "email": "other_hr@example.com",
                "password": "Password123!",
                "role": "hr",
            })
        with self.app.app_context():
            hr2 = User.query.filter_by(email="other_hr@example.com").first()
            hr2_otp = hr2.otp_code
        self.client.post("/api/auth/verify-otp", json={"email": "other_hr@example.com", "otp": hr2_otp})
        hr2_token = self._login("other_hr@example.com", "Password123!")
        idor_res = self.client.put(
            f"/api/company/applications/{app_id}/status",
            headers={"Authorization": f"Bearer {hr2_token}"},
            json={"status": "Shortlisted"},
        )
        self.assertEqual(idor_res.status_code, 403)

        # Withdraw application
        wd = self.client.post(f"/api/student/applications/{app_id}/withdraw", headers=s_headers)
        self.assertEqual(wd.status_code, 200)

        # Single notification mark-as-read
        notifs = self.client.get("/api/student/notifications", headers=s_headers).get_json()
        self.assertGreater(len(notifs), 0)
        mark_res = self.client.post(f"/api/student/notifications/{notifs[0]['id']}/read", headers=s_headers)
        self.assertEqual(mark_res.status_code, 200)

        # Interviews & offers include 'role'
        interviews = self.client.get("/api/student/interviews", headers=s_headers).get_json()
        self.assertGreater(len(interviews), 0)
        self.assertTrue(interviews[0]["role"])

        offers = self.client.get("/api/student/offers", headers=s_headers).get_json()
        self.assertGreater(len(offers), 0)
        self.assertTrue(offers[0]["role"])


if __name__ == "__main__":
    unittest.main()
