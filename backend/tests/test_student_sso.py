import os
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

import main
from student_sso import COOKIE_NAME, issue_token, read_student_token


class StudentSsoTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {
            "STUDENT_JWT_REQUIRED": "true",
            "STUDENT_JWT_SIGNING_KEY": "s" * 40,
            "STUDENT_SSO_EXCHANGE_SECRET": "e" * 40,
        })
        env.start()
        self.addCleanup(env.stop)
        self.client = TestClient(main.app)

    def test_direct_api_requires_jwt_and_enforces_student_id(self):
        url = "/student-learning-profile?student_id=72&chapter_id=1"
        self.assertEqual(self.client.get(url).status_code, 401)
        self.assertEqual(self.client.get(url, headers={"Authorization": "Bearer invalid"}).status_code, 401)
        token = issue_token(71)
        self.assertEqual(self.client.get(url, headers={"Authorization": f"Bearer {token}"}).status_code, 403)

    def test_browser_cookie_requires_shared_session_cookie(self):
        token = issue_token(71)
        url = "/student-learning-profile?student_id=72&chapter_id=1"
        self.client.cookies.set(COOKIE_NAME, token)
        self.assertEqual(self.client.get(url).status_code, 401)
        self.client.cookies.set("authjs.session-token", "portal-session")
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_exchange_returns_matching_profiles_before_issuing_token(self):
        rows = [
            {"student_id": 71, "admission_no": "TEST-A", "full_name": "Student A", "class_name": "Grade 8", "section": "A"},
            {"student_id": 72, "admission_no": "TEST-B", "full_name": "Student B", "class_name": "Grade 8", "section": "A"},
        ]
        cursor = SimpleNamespace(execute=AsyncMock(), fetchall=AsyncMock(side_effect=[rows, [rows[1]], []]))

        @asynccontextmanager
        async def cursor_context(**kwargs):
            yield cursor

        @asynccontextmanager
        async def connection():
            yield SimpleNamespace(cursor=cursor_context)

        payload = {"method": "phone", "identifier": "+91 9900000000"}
        trusted = {"x-sso-secret": "e" * 40}
        with patch.object(main, "get_connection", connection):
            self.assertEqual(self.client.post("/auth/sso-token", json=payload).status_code, 403)
            options = self.client.post("/auth/sso-token", json=payload, headers=trusted)
            self.assertEqual(options.json(), {"students": rows})
            selected = self.client.post("/auth/sso-token", json={**payload, "admission_no": "TEST-B"}, headers=trusted)
            self.assertEqual(read_student_token(selected.json()["access_token"]), (72, "TEST-B", True))
            refused = self.client.post("/auth/sso-token", json={**payload, "admission_no": "TEST-OTHER"}, headers=trusted)
            self.assertEqual(refused.status_code, 403)
        self.assertEqual(cursor.execute.await_args.args[1], ("phone", "9900000000", "9900000000", "9900000000", None, None, "TEST-OTHER", "TEST-OTHER", True))
        self.assertIn("student.is_active IS TRUE", cursor.execute.await_args.args[0])


    def test_admission_selection_requires_student_jwt_enforcement(self):
        payload = {"method": "email", "identifier": "siblings@example.com", "admission_no": "TEST-B"}
        with patch.dict(os.environ, {"STUDENT_JWT_REQUIRED": "false"}):
            response = self.client.post("/auth/sso-token", json=payload,
                                        headers={"x-sso-secret": "e" * 40})
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("access_token", response.json())


    def test_selected_token_binds_dashboard_to_admission_number(self):
        cursor = SimpleNamespace(execute=AsyncMock(), fetchone=AsyncMock(side_effect=[{"student_id": 72}, None]))

        @asynccontextmanager
        async def cursor_context(**kwargs):
            yield cursor

        @asynccontextmanager
        async def connection():
            yield SimpleNamespace(cursor=cursor_context)

        token = issue_token(72, "TEST-B", selected_profile=True)
        headers = {"Authorization": f"Bearer {token}"}
        url = "/student-learning-profile?student_id=71&chapter_id=1"
        with patch.object(main, "get_connection", connection):
            self.assertEqual(self.client.get(url, headers=headers).status_code, 403)
            self.assertEqual(self.client.get(url, headers=headers).status_code, 401)
        self.assertEqual(cursor.execute.await_args.args[1], ("TEST-B", 72, True))
        self.assertIn("WHERE admission_no = %s", cursor.execute.await_args.args[0])
