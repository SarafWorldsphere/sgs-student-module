import os
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

import main
from student_sso import COOKIE_NAME, issue_token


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
            {"student_id": 71, "full_name": "Student A", "class_name": "Grade 8", "section": "A"},
            {"student_id": 72, "full_name": "Student B", "class_name": "Grade 8", "section": "A"},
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
            selected = self.client.post("/auth/sso-token", json={**payload, "student_id": 72}, headers=trusted)
            self.assertEqual(main.read_token(selected.json()["access_token"]), 72)
            refused = self.client.post("/auth/sso-token", json={**payload, "student_id": 99}, headers=trusted)
            self.assertEqual(refused.status_code, 403)
        self.assertEqual(cursor.execute.await_args.args[1], ("phone", "9900000000", "9900000000", "9900000000", 99, 99))
