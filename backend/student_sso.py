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
    admission_no: str | None = Field(default=None, min_length=1, max_length=50, pattern=r"\S")


def signing_key() -> str:
    key = os.getenv("STUDENT_JWT_SIGNING_KEY", "")
    if len(key.encode()) < 32:
        raise HTTPException(503, "Student JWT signing is not configured.")
    return key


def issue_token(student_id: int, admission_no: str | None = None, *, selected_profile: bool = False) -> str:
    now = datetime.now(timezone.utc)
    claims = {
        "sub": str(student_id), "role": "student", "iss": ISSUER, "aud": AUDIENCE,
        "iat": now, "exp": now + timedelta(seconds=TOKEN_SECONDS),
    }
    if admission_no is not None:
        claims["admission_no"] = admission_no
    if selected_profile:
        claims["selected_profile"] = True
    return jwt.encode(claims, signing_key(), algorithm="HS256")


def read_student_token(token: str) -> tuple[int, str | None, bool]:
    key = signing_key()
    try:
        claims = jwt.decode(token, key, algorithms=["HS256"], issuer=ISSUER, audience=AUDIENCE,
                            options={"require": ["sub", "role", "iss", "aud", "iat", "exp"]})
        student_id = int(claims["sub"])
        if claims["role"] != "student" or student_id <= 0:
            raise ValueError("Invalid student identity")
        admission_no = claims.get("admission_no")
        selected_profile = claims.get("selected_profile", False)
        if (admission_no is not None and
            (not isinstance(admission_no, str) or not admission_no.strip() or len(admission_no) > 50)):
            raise ValueError("Invalid admission number")
        if not isinstance(selected_profile, bool) or (selected_profile and admission_no is None):
            raise ValueError("Invalid student profile selection")
        return student_id, admission_no, selected_profile
    except (jwt.InvalidTokenError, ValueError) as error:
        raise HTTPException(401, "Invalid or expired Student session.") from error


def read_token(token: str) -> int:
    return read_student_token(token)[0]
