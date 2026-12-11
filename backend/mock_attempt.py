import base64
import hmac
import json
import os
import time
from uuid import uuid4

from fastapi import HTTPException


def signing_key() -> bytes:
    secret = os.getenv("STUDENT_MOCK_TEST_SECRET", "").strip()
    if len(secret) < 32:
        raise HTTPException(status_code=503, detail="Mock Test result saving is not configured.")
    return secret.encode()


def create_attempt(student_id: int, chapter_id: int, answers: list[int], *, test_id: int | None = None) -> str:
    payload = {
        "attempt": str(uuid4()),
        "student": student_id,
        "chapter": chapter_id,
        "answers": answers,
        "expires": int(time.time()) + 3600,
    }
    if test_id is not None:
        payload["test_id"] = test_id
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode())
    signature = hmac.digest(signing_key(), encoded, "sha256").hex()
    return encoded.decode() + "." + signature


def read_attempt(token: str, student_id: int) -> dict:
    key = signing_key()
    try:
        encoded, signature = token.split(".", 1)
        if not hmac.compare_digest(hmac.digest(key, encoded.encode(), "sha256").hex(), signature):
            raise ValueError
        attempt = json.loads(base64.urlsafe_b64decode(encoded))
    except (ValueError, UnicodeError) as error:
        raise HTTPException(status_code=400, detail="Invalid Mock Test attempt.") from error
    if attempt["student"] != student_id:
        raise HTTPException(status_code=403, detail="This Mock Test belongs to another student.")
    if attempt["expires"] < time.time():
        raise HTTPException(status_code=409, detail="This Mock Test attempt has expired.")
    return attempt
