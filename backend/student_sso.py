"""Student access JWTs issued after a trusted portal exchange."""
from datetime import datetime, timedelta, timezone
import os
from typing import Literal

from fastapi import HTTPException
import jwt
from pydantic import BaseModel, Field

COOKIE_NAME = "sgs_student_access"
TOKEN_SECONDS = 30 * 24 * 60 * 60
ISSUER = "sgs-student"
AUDIENCE = "sgs-student-dashboard"


class StudentExchange(BaseModel):
    method: Literal["email", "phone"]
    identifier: str = Field(min_length=3, max_length=254)
    student_id: int | None = Field(default=None, gt=0)


def signing_key() -> str:
    key = os.getenv("STUDENT_JWT_SIGNING_KEY", "")
    if len(key.encode()) < 32:
        raise HTTPException(503, "Student JWT signing is not configured.")
    return key


def issue_token(student_id: int) -> str:
    now = datetime.now(timezone.utc)
    return jwt.encode({
        "sub": str(student_id), "role": "student", "iss": ISSUER, "aud": AUDIENCE,
        "iat": now, "exp": now + timedelta(seconds=TOKEN_SECONDS),
    }, signing_key(), algorithm="HS256")


def read_token(token: str) -> int:
    key = signing_key()
    try:
        claims = jwt.decode(token, key, algorithms=["HS256"], issuer=ISSUER, audience=AUDIENCE,
                            options={"require": ["sub", "role", "iss", "aud", "iat", "exp"]})
        student_id = int(claims["sub"])
        if claims["role"] != "student" or student_id <= 0:
            raise ValueError("Invalid student identity")
        return student_id
    except (jwt.InvalidTokenError, ValueError) as error:
        raise HTTPException(401, "Invalid or expired Student session.") from error
