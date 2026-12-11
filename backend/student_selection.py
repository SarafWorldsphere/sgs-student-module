import base64
import binascii
import hashlib
import hmac
import json
import os
import time
from contextvars import ContextVar

from fastapi import HTTPException
from saraswati_tenant import current_school
from starlette.requests import Request

from student_access import SSS_TENANT_ID

COOKIE_NAME = "sss_student_selection"
AUDIENCE = "sss-student-selection"
_ticket = ContextVar("student_selection_ticket", default=None)


class StudentSelectionMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        reset = _ticket.set(Request(scope).cookies.get(COOKIE_NAME))
        try:
            await self.app(scope, receive, send)
        finally:
            _ticket.reset(reset)


def verify_student_selection(ticket: str, secret: str, tenant_id: str, now: int) -> int:
    payload, signature = ticket.split(".")
    expected = hmac.new(secret.encode(), payload.encode("ascii"), hashlib.sha256).digest()
    expected_signature = base64.urlsafe_b64encode(expected).rstrip(b"=").decode("ascii")
    if not hmac.compare_digest(expected_signature, signature):
        raise ValueError("Invalid student selection signature")
    decoded = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    if (not isinstance(decoded, dict) or decoded.get("aud") != AUDIENCE
            or decoded.get("tenantId") != tenant_id
            or type(decoded.get("exp")) is not int or decoded["exp"] <= now):
        raise ValueError("Invalid or expired student selection")
    student_id = decoded.get("studentId")
    if (not isinstance(student_id, str) or not student_id.isascii()
            or not student_id.isdecimal() or len(student_id) > 19):
        raise ValueError("Invalid student ID")
    value = int(student_id)
    if not 1 <= value <= 9223372036854775807:
        raise ValueError("Invalid student ID")
    return value


def student_selection_enabled() -> bool:
    return bool(os.getenv("STUDENT_SELECTION_SECRET", "").strip()) and str(current_school().tenant_id) == SSS_TENANT_ID


def selected_student_id() -> int | None:
    secret = os.getenv("STUDENT_SELECTION_SECRET", "").strip()
    if not secret or str(current_school().tenant_id) != SSS_TENANT_ID:
        return None
    if len(secret.encode()) < 32:
        raise HTTPException(status_code=503, detail="Student selection is not configured.")
    try:
        return verify_student_selection(_ticket.get() or "", secret, SSS_TENANT_ID, int(time.time()))
    except (ValueError, TypeError, binascii.Error) as error:
        raise HTTPException(status_code=401, detail="Sign in and select a student to continue.") from error


def require_selected_student(student_id: int) -> None:
    selected = selected_student_id()
    if selected is not None and selected != student_id:
        raise HTTPException(status_code=403, detail="This student is not selected for your session.")
