from typing import Literal
from uuid import UUID, uuid4
from contextvars import ContextVar
from hmac import compare_digest
import os
import json
import base64
import logging
import mimetypes
import re
import unicodedata
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

import psycopg
import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request as IncomingRequest
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from student_sso import COOKIE_NAME, TOKEN_SECONDS, StudentExchange, issue_token, read_student_token, read_token, signing_key as student_jwt_signing_key
from pydantic import BaseModel, Field
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import PoolTimeout
from starlette.concurrency import run_in_threadpool

from database import initialize_database_pool, close_database_pool, database_connection

from ai_learning_path_service import classify_reader, get_learning_path_generator
from student_analysis import (
    LEARNING_TEST_CATEGORIES, create_student_analysis_router, fetch_analysis_rows,
    summarize_learning_performance,
)
from student_timetable import create_student_timetable_router
from notification_order import newest_notifications
from mock_attempt import create_attempt, read_attempt, signing_key
from utils.ai_tracker import log_ai_usage


load_dotenv(Path(__file__).resolve().parent / ".env", override=True)

logger = logging.getLogger(__name__)
@asynccontextmanager
async def lifespan(_app: FastAPI):
    await initialize_database_pool()
    try:
        yield
    finally:
        await close_database_pool()


app = FastAPI(title="SGS Chapter Content API", lifespan=lifespan)


student_session_id: ContextVar[int | None] = ContextVar("student_session_id", default=None)


@app.middleware("http")
async def authenticate_student_api(request: IncomingRequest, call_next):
    if (os.getenv("STUDENT_JWT_REQUIRED", "").lower() != "true"
        or request.method == "OPTIONS"
        or request.url.path in {"/health", "/health/db", "/auth/sso-token"}):
        return await call_next(request)

    authorization = request.headers.get("authorization")
    scheme, _, bearer = (authorization or "").partition(" ")
    token = bearer if scheme.lower() == "bearer" else request.cookies.get(COOKIE_NAME)
    if scheme.lower() != "bearer" and not any(
        value and re.fullmatch(r"(?:__Secure-)?authjs\.session-token(?:\.\d+)?", name)
        for name, value in request.cookies.items()
    ):
        token = None
    try:
        if not token:
            raise HTTPException(401, "Student sign-in is required.")
        student_id, admission_no, selected_profile = read_student_token(token)
        if admission_no is not None:
            student_id = await resolve_student_admission(student_id, admission_no, selected_profile)
        context = student_session_id.set(student_id)
    except HTTPException as error:
        return JSONResponse({"detail": error.detail}, status_code=error.status_code,
                            headers={"Cache-Control": "no-store"})
    try:
        return await call_next(request)
    finally:
        student_session_id.reset(context)


async def resolve_student_admission(student_id: int, admission_no: str, selected_profile: bool) -> int:
    async with get_connection() as connection:
        async with connection.cursor(row_factory=dict_row) as cursor:
            await cursor.execute(
                """SELECT student_id FROM sgs_student_master
                   WHERE admission_no = %s AND student_id = %s
                     AND COALESCE(record_status, 'Active') = 'Active'
                     AND (NOT %s OR (is_active IS TRUE AND record_status = 'Active'))""",
                (admission_no, student_id, selected_profile),
            )
            student = await cursor.fetchone()
    if student is None:
        raise HTTPException(401, "Selected Student profile is no longer available. Sign in again.")
    return student["student_id"]


def enforce_student_id(requested_id: int) -> None:
    current_id = student_session_id.get()
    if current_id is not None and requested_id != current_id:
        raise HTTPException(403, "Student access is required.")


@app.post("/auth/sso-token")
async def exchange_student_sso(payload: StudentExchange, request: IncomingRequest):
    secret = os.getenv("STUDENT_SSO_EXCHANGE_SECRET", "")
    if len(secret.encode()) < 32:
        raise HTTPException(503, "Student SSO is not configured.")
    received = request.headers.get("x-sso-secret", "")
    if not compare_digest(received.encode(), secret.encode()):
        raise HTTPException(403, "Student SSO exchange refused.")
    student_jwt_signing_key()
    identifier = payload.identifier.strip()
    if payload.method == "phone":
        identifier = re.sub(r"[^0-9]", "", identifier)
        if len(identifier) == 12 and identifier.startswith("91"):
            identifier = identifier[2:]
        if len(identifier) != 10:
            raise HTTPException(400, "Invalid Student phone number.")
    selected_profile = payload.admission_no is not None or payload.student_id is not None
    if selected_profile and os.getenv("STUDENT_JWT_REQUIRED", "").lower() != "true":
        raise HTTPException(503, "Student JWT enforcement is required for sibling selection.")
    query = r"""
        SELECT student.student_id, student.admission_no, student.full_name, student.section,
               COALESCE(NULLIF(BTRIM(class_master.class_name), ''), student.class_name) AS class_name
        FROM sgs_student_master student
        LEFT JOIN sgs_class_master class_master ON class_master.class_id = student.class_id
        WHERE COALESCE(student.record_status, 'Active') = 'Active'
          AND CASE WHEN %s = 'phone' THEN
              REGEXP_REPLACE(COALESCE(student.student_phone::text, ''), '[^0-9]', '', 'g')
              IN (%s, '91' || %s)
              ELSE LOWER(BTRIM(student.student_email)) = LOWER(%s) END
          AND (%s::bigint IS NULL OR student.student_id = %s)
          AND (%s::text IS NULL OR student.admission_no = %s)
          AND (NOT %s OR (student.is_active IS TRUE AND student.record_status = 'Active'))
        ORDER BY student.full_name, student.student_id
    """
    async with get_connection() as connection:
        async with connection.cursor(row_factory=dict_row) as cursor:
            await cursor.execute(query, (payload.method, identifier, identifier, identifier,
                                         payload.student_id, payload.student_id,
                                         payload.admission_no, payload.admission_no, selected_profile))
            students = await cursor.fetchall()
    if not students:
        raise HTTPException(403, "No active Student profile matches the verified account.")
    if len(students) > 1 and os.getenv("STUDENT_JWT_REQUIRED", "").lower() != "true":
        raise HTTPException(503, "Student JWT enforcement is required for sibling selection.")
    if len(students) > 1:
        return JSONResponse({"students": students}, headers={"Cache-Control": "no-store"})
    student = students[0]
    admission_no = student["admission_no"]
    if selected_profile and not admission_no:
        raise HTTPException(403, "The selected Student profile has no admission number.")
    result = {
        "access_token": issue_token(student["student_id"], admission_no or None, selected_profile=selected_profile),
        "expires_in": TOKEN_SECONDS,
    }
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


def get_cors_origins() -> list[str]:
    local_origins = [
        "http://localhost:3000",
        "http://localhost:3001",
        "http://localhost:3002",
        "http://localhost:3004",
        "http://127.0.0.1:3000",
        "http://127.0.0.1:3001",
        "http://127.0.0.1:3002",
        "http://127.0.0.1:3004",
    ]
    configured_origins = os.getenv("CORS_ALLOW_ORIGINS", "")
    if configured_origins:
        configured = [
            origin.strip().rstrip("/")
            for origin in configured_origins.split(",")
            if origin.strip()
        ]
        return list(dict.fromkeys([*configured, *local_origins]))

    return local_origins


app.add_middleware(
    CORSMiddleware,
    allow_origins=get_cors_origins(),
    allow_credentials=True,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)


class LearningProfileInput(BaseModel):
    student_id: int = Field(..., ge=1)
    chapter_id: int = Field(..., ge=1)
    chapter_title: str = Field(..., min_length=1, max_length=160)
    reading_time_minutes: int = Field(..., ge=0, le=600)
    quiz_score: int = Field(..., ge=0, le=100)
    retry_count: int = Field(..., ge=0, le=50)
    comprehension_score: int = Field(..., ge=0, le=100)


class SavedQuizSubmission(BaseModel):
    attempt_id: UUID
    answers: list[int] = Field(min_length=1, max_length=10)


class SavedPracticeProgress(BaseModel):
    answers: list[int | None] = Field(max_length=10)
    remaining_seconds: int | None = Field(default=None, ge=1, le=900)


class SavedLearningPathInput(BaseModel):
    subject_id: int = Field(ge=1)
    classification: str = Field(pattern=r"^(Fast Reader|Average Reader|Slow Reader)$")
    learning_path: dict


class PerformanceLearningPathInput(BaseModel):
    student_id: int = Field(..., ge=1)
    subject_id: int | None = Field(default=None, ge=1)



class StudyContentGenerationInput(BaseModel):
    student_id: int = Field(..., ge=1)
    chapter_content_id: int = Field(..., ge=1)
    subject_id: int | None = Field(default=None, ge=1)
    classification: str | None = Field(default=None, max_length=40)


class QuizGenerationInput(BaseModel):
    chapter_id: int = Field(..., ge=1)
    question_count: int = Field(default=5, ge=3, le=10)
    user_email: str = Field(..., min_length=3, max_length=150)


class MockTestGenerationInput(BaseModel):
    chapter_id: int = Field(..., ge=1)


class MockTestResultInput(BaseModel):
    attempt_token: str = Field(min_length=1, max_length=4096)
    answers: list[int | None] = Field(min_length=5, max_length=5)


class QuizResultInput(BaseModel):
    student_email: str = Field(..., min_length=3, max_length=150)
    chapter_id: int = Field(..., ge=1)
    score: float = Field(..., ge=0)
    total_marks: float = Field(..., gt=0)
    percentage: float = Field(..., ge=0, le=100)


class TextTranslationBatchInput(BaseModel):
    texts: list[str] = Field(..., min_length=1, max_length=80)
    target_language: str = Field(..., min_length=2, max_length=80)
    source_language: str | None = Field(default=None, max_length=80)
    user_email: str | None = Field(default=None, min_length=3, max_length=150)


class TextTranslationInput(BaseModel):
    text: str = Field(..., min_length=1, max_length=12000)
    target_language: str = Field(..., min_length=2, max_length=80)
    source_language: str | None = Field(default=None, max_length=80)
    user_email: str | None = Field(default=None, min_length=3, max_length=150)


class AssignmentSubmissionInput(BaseModel):
    assignment_id: int = Field(..., ge=1)
    student_email: str | None = Field(default=None, min_length=3, max_length=150)
    file_name: str = Field(..., min_length=1, max_length=255)
    file_type: str | None = Field(default=None, max_length=160)
    file_size: int = Field(..., ge=1, le=10 * 1024 * 1024)
    file_content_base64: str = Field(..., min_length=1)


class NotificationReadInput(BaseModel):
    notification_ids: list[str] = Field(default_factory=list, max_length=100)


@asynccontextmanager
async def get_connection():
    try:
        async with database_connection() as connection:
            yield connection
    except PoolTimeout as error:
        raise HTTPException(status_code=503, detail="Database is busy. Please try again shortly.") from error
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail="Database pool is unavailable.") from error


STUDY_MATERIAL_ENTITY_TYPE = "CHAPTER_STUDY_MATERIAL"


def get_s3_client():
    region = (os.getenv("AWS_REGION") or "").strip()
    access_key = (os.getenv("AWS_ACCESS_KEY_ID") or "").strip()
    secret_key = (os.getenv("AWS_SECRET_ACCESS_KEY") or "").strip()

    if not region or not access_key or not secret_key:
        raise HTTPException(
            status_code=500,
            detail="AWS S3 credentials are not fully configured in backend/.env.",
        )

    return boto3.client(
        "s3",
        region_name=region,
        endpoint_url=f"https://s3.{region}.amazonaws.com",
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        aws_session_token=(os.getenv("AWS_SESSION_TOKEN") or "").strip() or None,
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "virtual"},
        ),
    )


def parse_s3_location(file_url: str) -> tuple[str, str]:
    parsed = urlparse(file_url)
    if parsed.scheme != "s3" or not parsed.netloc or not parsed.path.lstrip("/"):
        raise ValueError("File metadata must contain an s3://bucket/object-key URL.")

    return parsed.netloc, parsed.path.lstrip("/")


def sanitize_content_disposition_filename(file_name: str) -> str:
    original_name = str(file_name or "")
    original_suffix = Path(original_name).suffix
    normalized_stem = unicodedata.normalize("NFKD", Path(original_name).stem)
    ascii_stem = normalized_stem.encode("ascii", "ignore").decode("ascii")
    cleaned_stem = "".join(
        character
        for character in ascii_stem
        if character.isalnum() or character in {" ", ".", "-", "_", "(", ")"}
    ).strip(" .")
    normalized_suffix = unicodedata.normalize("NFKD", original_suffix).encode("ascii", "ignore").decode("ascii")
    safe_suffix = "".join(character for character in normalized_suffix if character.isalnum() or character == ".")[:16]
    return f"{(cleaned_stem[:160] or 'assignment-material')}{safe_suffix}"


def create_material_urls(file_url: str, file_name: str) -> tuple[str, str]:
    bucket, object_key = parse_s3_location(file_url)
    configured_bucket = (os.getenv("AWS_S3_BUCKET_NAME") or "").strip()
    if configured_bucket and bucket != configured_bucket:
        raise ValueError("File metadata points to a different S3 bucket.")

    expires_in = int(os.getenv("AWS_S3_PRESIGNED_URL_EXPIRY", "3600"))
    expires_in = max(60, min(expires_in, 604800))
    safe_name = sanitize_content_disposition_filename(file_name)
    response_content_type = mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
    client = get_s3_client()
    common = {
        "Bucket": bucket,
        "Key": object_key,
        "ResponseContentType": response_content_type,
    }
    view_url = client.generate_presigned_url(
        "get_object",
        Params={**common, "ResponseContentDisposition": f'inline; filename="{safe_name}"'},
        ExpiresIn=expires_in,
    )
    download_url = client.generate_presigned_url(
        "get_object",
        Params={**common, "ResponseContentDisposition": f'attachment; filename="{safe_name}"'},
        ExpiresIn=expires_in,
    )
    return view_url, download_url


async def fetch_current_student_record(student_email: str | None = None) -> dict:
    identity_filter = """
        AND (
            LOWER(BTRIM(student.student_email)) = LOWER(BTRIM(%s))
            OR (
                LENGTH(REGEXP_REPLACE(%s, '\\D', '', 'g')) >= 10
                AND LENGTH(REGEXP_REPLACE(COALESCE(student.student_phone, ''), '\\D', '', 'g')) >= 10
                AND RIGHT(REGEXP_REPLACE(student.student_phone, '\\D', '', 'g'), 10)
                    = RIGHT(REGEXP_REPLACE(%s, '\\D', '', 'g'), 10)
            )
        )
    """ if student_email else ""
    token_student_id = student_session_id.get()
    if token_student_id is not None:
        identity_filter = "AND student.student_id = %s"
    query = f"""
        SELECT
            student.student_id,
            student.full_name,
            student.roll_no,
            student.admission_no,
            student.class_id,
            COALESCE(NULLIF(BTRIM(class_master.class_name), ''), NULLIF(BTRIM(student.class_name), ''), student.class_id::text) AS class_name,
            student.section,
            student.student_email,
            student.student_phone
        FROM sgs_student_master student
        LEFT JOIN sgs_class_master class_master
          ON class_master.class_id = student.class_id
        WHERE COALESCE(student.record_status, 'Active') = 'Active'
          {identity_filter}
        ORDER BY
            CASE WHEN student.admission_no IS NULL THEN 1 ELSE 0 END,
            student.student_id DESC
        LIMIT 1;
    """

    async with get_connection() as connection:
        async with connection.cursor(row_factory=dict_row) as cursor:
            values = (student_email, student_email, student_email) if student_email else ()
            await cursor.execute(query, (token_student_id,) if token_student_id is not None else values)
            student = await cursor.fetchone()

    if student is None:
        detail = "No active student found for the logged-in email or phone number." if student_email else "No active student found."
        raise HTTPException(status_code=404, detail=detail)

    return student


async def fetch_student_with_class(student_email: str) -> dict:
    student = await fetch_current_student_record(student_email)
    if student.get("class_id") is None:
        raise HTTPException(status_code=409, detail="The logged-in student is not assigned to a class.")
    return student


async def fetch_student_email(student_id: int) -> str | None:
    """Resolve an active student's email for AI usage attribution."""
    try:
        async with get_connection() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    """
                    SELECT NULLIF(BTRIM(student_email), '')
                    FROM sgs_student_master
                    WHERE student_id = %s
                      AND COALESCE(record_status, 'Active') = 'Active'
                    LIMIT 1;
                    """,
                    (student_id,),
                )
                row = await cursor.fetchone()
                return row[0] if row else None
    except psycopg.Error:
        return None


app.include_router(create_student_timetable_router(get_connection, fetch_current_student_record))


def extract_json_object(content: str) -> dict:
    cleaned = content.strip()

    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`").strip()
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:].strip()

    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise
        parsed = json.loads(cleaned[start : end + 1])

    if not isinstance(parsed, dict):
        raise ValueError("Expected a JSON object.")

    return parsed


def read_json_response(request):
    with urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


async def gemini_generate_json(
    prompt: str,
    max_output_tokens: int = 4096,
    *,
    module_name: str,
    feature_used: str,
    user_email: str | None = None,
    resource_parts: list[dict] | None = None,
) -> dict:
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not configured.")

    base_url = os.getenv("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com").rstrip("/")
    primary_model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
    fallback_models = os.getenv("GEMINI_FALLBACK_MODELS", "gemini-2.0-flash,gemini-2.0-flash-lite")
    model_names = []

    for model_name in [primary_model, *fallback_models.split(",")]:
        cleaned_model = model_name.strip()
        if cleaned_model and cleaned_model not in model_names:
            model_names.append(cleaned_model)

    payload = {
        "contents": [
            {
                "role": "user",
                "parts": [*(resource_parts or []), {"text": prompt}],
            }
        ],
        "generationConfig": {
            "responseMimeType": "application/json",
            "temperature": 0.25,
            "maxOutputTokens": max_output_tokens,
        },
    }

    errors = []
    for model_name in model_names:
        model = quote(model_name, safe="")
        request = Request(
            f"{base_url}/v1beta/models/{model}:generateContent?key={api_key}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        try:
            body = await run_in_threadpool(read_json_response, request)
        except HTTPError as error:
            try:
                error_body = json.loads(error.read().decode("utf-8"))
                message = error_body.get("error", {}).get("message")
            except (json.JSONDecodeError, UnicodeDecodeError):
                message = None
            errors.append(f"{model_name}: {message or f'Gemini API error {error.code}.'}")
            continue
        except URLError as error:
            errors.append(f"{model_name}: Gemini connection failed: {error.reason}")
            continue

        try:
            parts = body["candidates"][0]["content"]["parts"]
            content = "\n".join(part.get("text", "") for part in parts).strip()
            parsed_content = extract_json_object(content)
            await log_ai_usage(
                module_name=module_name,
                feature_used=feature_used,
                user_email=user_email,
                response=body,
            )
            return parsed_content
        except (KeyError, IndexError, json.JSONDecodeError, ValueError):
            errors.append(f"{model_name}: Gemini returned an invalid JSON response.")
            continue

    raise RuntimeError("Gemini translation failed. " + " | ".join(errors))


def parse_date_value(value) -> date | None:
    if value is None:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def get_due_status(due_date_value) -> dict:
    due_date = parse_date_value(due_date_value)
    if due_date is None:
        return {"label": "Upcoming", "priority": "low", "days_left": None, "is_countable": False}

    days_left = (due_date - date.today()).days
    if days_left < 0:
        return {"label": "Overdue", "priority": "high", "days_left": days_left, "is_countable": True}
    if days_left == 0:
        return {"label": "Due Today", "priority": "high", "days_left": days_left, "is_countable": True}
    if days_left <= 3:
        return {"label": "Due Soon", "priority": "medium", "days_left": days_left, "is_countable": True}
    if days_left <= 7:
        return {"label": "Upcoming", "priority": "low", "days_left": days_left, "is_countable": False}

    return {"label": "Later", "priority": "low", "days_left": days_left, "is_countable": False}


async def apply_ai_assignment_messages(
    assignments: list[dict],
    user_email: str | None = None,
) -> list[dict]:
    if not assignments:
        return assignments

    if not os.getenv("GEMINI_API_KEY"):
        raise RuntimeError("GEMINI_API_KEY is required for assignment due alerts.")

    prompt = f"""
        You are a helpful school assistant. Rewrite assignment due alerts for a student.

        Return only valid JSON in this exact shape:
        {{
          "alerts": [
            {{"assignment_id": 1, "message": "short student-friendly alert"}}
          ]
        }}

        Rules:
        - Keep each message under 24 words.
        - Mention urgency clearly for overdue, due today, and due soon assignments.
        - Do not invent dates, marks, or submission details.
        - Use simple school-student language.

        Assignments:
        {json.dumps(assignments, default=str, ensure_ascii=False)}
    """

    generated = await gemini_generate_json(
        prompt,
        max_output_tokens=2048,
        module_name="Assignments",
        feature_used="Assignment Due Alert Generation",
        user_email=user_email,
    )

    messages = {}
    for item in generated.get("alerts", []):
        if not isinstance(item, dict):
            continue
        assignment_id = item.get("assignment_id")
        message = str(item.get("message") or "").strip()
        if assignment_id is not None and message:
            messages[int(assignment_id)] = message[:260]

    for assignment in assignments:
        message = messages.get(int(assignment["assignment_id"]))
        if not message:
            raise RuntimeError("Gemini did not return an alert message for every due assignment.")
        assignment["message"] = message

    return assignments


@app.get("/health")
def health_check():
    return {"status": "ok"}


@app.get("/health/db")
async def database_health_check():
    try:
        async with get_connection() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute("SELECT 1;")
                await cursor.fetchone()
    except psycopg.Error as error:
        raise HTTPException(status_code=503, detail="Database connection failed.") from error

    return {"status": "ok", "database": "connected"}


class SessionRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def verify_student_session(cookie: str) -> str:
    session_url = os.getenv("STUDENT_LOGIN_SESSION_URL", "").strip()
    parsed_url = urlparse(session_url)
    is_local = parsed_url.hostname in {"localhost", "127.0.0.1"}
    if not parsed_url.hostname or parsed_url.path != "/api/auth/session" or (
        parsed_url.scheme != "https" and not (is_local and parsed_url.scheme == "http")
    ):
        raise HTTPException(status_code=503, detail="Student session verification is not configured.")

    try:
        request = Request(session_url, headers={"Cookie": cookie, "Accept": "application/json"})
        with build_opener(SessionRedirectHandler()).open(request, timeout=5) as response:
            session = json.load(response)
    except HTTPError as error:
        if error.code in {401, 403}:
            raise HTTPException(status_code=401, detail="Student sign-in is required.") from error
        raise HTTPException(status_code=503, detail="Unable to verify the login session.") from error
    except (URLError, OSError, ValueError) as error:
        raise HTTPException(status_code=503, detail="Unable to verify the login session.") from error

    user = session.get("user") if isinstance(session, dict) else None
    if not isinstance(user, dict):
        raise HTTPException(status_code=401, detail="Student sign-in is required.")

    phone = user.get("phone")
    if isinstance(phone, str) and phone.strip():
        if user.get("role") != "Student":
            raise HTTPException(status_code=403, detail="Student access is required.")
        return phone.strip()

    email = user.get("email")
    if not isinstance(email, str) or not email.strip():
        raise HTTPException(status_code=401, detail="Student sign-in is required.")
    return email.strip()


async def get_verified_student_identity(request: IncomingRequest) -> str:
    if student_session_id.get() is not None:
        student = await fetch_current_student_record()
        return student["student_email"] or student["student_phone"] or str(student["student_id"])
    cookie = request.headers.get("cookie")
    if not cookie:
        raise HTTPException(status_code=401, detail="Student sign-in is required.")
    return await run_in_threadpool(verify_student_session, cookie)


app.include_router(create_student_analysis_router(
    get_connection, fetch_current_student_record, get_verified_student_identity
))


@app.get("/students/current")
async def get_current_student(request: IncomingRequest):
    identity = await get_verified_student_identity(request)
    try:
        student = await fetch_current_student_record(identity)
        if student_session_id.get() is not None and request.cookies.get(COOKIE_NAME):
            portal_identity = await run_in_threadpool(verify_student_session, request.headers.get("cookie", ""))
            if "@" in portal_identity:
                matches = portal_identity.strip().casefold() == (student["student_email"] or "").strip().casefold()
            else:
                phone = re.sub(r"[^0-9]", "", portal_identity)
                stored = re.sub(r"[^0-9]", "", str(student["student_phone"] or ""))
                matches = len(phone) >= 10 and phone[-10:] == stored[-10:]
            if not matches:
                raise HTTPException(401, "Student session does not match the signed-in account.")
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(
            status_code=500,
            detail="Student master table is missing. Create sgs_student_master in PostgreSQL.",
        ) from error
    except psycopg.Error as error:
        raise HTTPException(
            status_code=500,
            detail="Unable to fetch student details.",
        ) from error

    return {"student": student}


@app.get("/assignments/current")
async def get_current_assignments(
    email: str | None = Query(default=None, min_length=3, max_length=150),
):
    try:
        if not email:
            raise HTTPException(status_code=400, detail="Logged-in student email is required.")
        student = await fetch_student_with_class(email)
        student_id = student["student_id"]
        class_id = student["class_id"]
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT
                        a.assignment_id,
                        a.assignment_title,
                        a.assignment_text,
                        a.created_datetime,
                        a.due_date,
                        a.class_id,
                        a.subject_id,
                        r.assignment_result_id,
                        r.status AS submission_status,
                        r.marks_obtained,
                        r.total_marks,
                        r.percentage,
                        r.submitted_at,
                        r.submitted_file_name,
                        r.submitted_file_size
                    FROM sgs_assignment_master a
                    LEFT JOIN sgs_assignment_results r
                      ON r.assignment_id = a.assignment_id
                     AND r.student_id = %s
                     AND UPPER(COALESCE(r.record_status, 'ACTIVE')) = 'ACTIVE'
                    WHERE a.class_id = %s
                      AND COALESCE(a.record_status, 'Active') = 'Active'
                    ORDER BY a.created_datetime DESC NULLS LAST, a.assignment_id DESC
                    """,
                    (student_id, class_id),
                )
                assignments = await cursor.fetchall()

                attachment_rows = []
                assignment_ids = [assignment["assignment_id"] for assignment in assignments]
                if assignment_ids:
                    await cursor.execute(
                        """
                        SELECT
                            file_id,
                            entity_id AS assignment_id,
                            file_name,
                            file_url,
                            created_at
                        FROM sgs_file_storage_metadata
                        WHERE UPPER(BTRIM(entity_type)) = 'ASSIGNMENT_ATTACHMENT'
                          AND entity_id = ANY(%s)
                          AND LOWER(COALESCE(record_status, 'Active')) = 'active'
                        ORDER BY created_at DESC NULLS LAST, file_id DESC;
                        """,
                        (assignment_ids,),
                    )
                    attachment_rows = await cursor.fetchall()
    except psycopg.errors.UndefinedColumn as error:
        logger.exception("Assignment query references a missing database column.")
        raise HTTPException(
            status_code=500,
            detail="Assignment submission columns are missing. Run the assignment schema migration.",
        ) from error
    except psycopg.errors.UndefinedTable as error:
        logger.exception("Assignment query references a missing database table.")
        raise HTTPException(
            status_code=500,
            detail="Assignment tables are missing. Confirm sgs_assignment_master and sgs_assignment_results exist.",
        ) from error
    except psycopg.Error as error:
        logger.exception("Unable to fetch assignments from PostgreSQL.")
        raise HTTPException(status_code=500, detail="Unable to fetch assignments.") from error

    attachments_by_assignment: dict[int, list[dict]] = {}
    try:
        for attachment in attachment_rows:
            view_url, download_url = await run_in_threadpool(create_material_urls,
                attachment["file_url"],
                attachment["file_name"],
            )
            attachments_by_assignment.setdefault(attachment["assignment_id"], []).append(
                {
                    "file_id": attachment["file_id"],
                    "file_name": attachment["file_name"],
                    "view_url": view_url,
                    "download_url": download_url,
                    "created_at": attachment["created_at"],
                }
            )
    except ValueError as error:
        raise HTTPException(status_code=500, detail=str(error)) from error
    except (BotoCoreError, ClientError) as error:
        raise HTTPException(status_code=502, detail="Unable to create assignment attachment links.") from error

    normalized_assignments = []
    for index, assignment in enumerate(assignments, start=1):
        submitted = bool(assignment.get("submitted_at") or assignment.get("submitted_file_name")) or str(
            assignment.get("submission_status") or ""
        ).strip().lower() in {"submitted", "completed", "graded", "evaluated"}
        normalized_assignments.append(
            {
                "number": index,
                "assignment_id": assignment["assignment_id"],
                "assignment_title": assignment.get("assignment_title") or "Assignment",
                "assignment_text": assignment.get("assignment_text") or "",
                "created_datetime": assignment.get("created_datetime"),
                "due_date": assignment.get("due_date"),
                "class_id": assignment.get("class_id"),
                "subject_id": assignment.get("subject_id"),
                "attachments": attachments_by_assignment.get(assignment["assignment_id"], []),
                "status": "Submitted" if submitted else (assignment.get("submission_status") or "Not Started"),
                "action": "View" if submitted else "Start",
                "submitted_at": assignment.get("submitted_at"),
                "marks_obtained": assignment.get("marks_obtained"),
                "total_marks": assignment.get("total_marks"),
                "percentage": assignment.get("percentage"),
                "submitted_file_name": assignment.get("submitted_file_name"),
                "submitted_file_size": assignment.get("submitted_file_size"),
            }
        )

    return {"student": student, "assignments": normalized_assignments}


@app.post("/assignments/submit")
async def submit_assignment(payload: AssignmentSubmissionInput):
    try:
        file_bytes = base64.b64decode(payload.file_content_base64, validate=True)
    except (ValueError, base64.binascii.Error) as error:
        raise HTTPException(status_code=400, detail="Invalid file content.") from error

    if len(file_bytes) != payload.file_size:
        raise HTTPException(status_code=400, detail="Uploaded file size does not match file metadata.")

    uploaded_key = None
    commit_started = False
    try:
        student = await fetch_current_student_record(payload.student_email)
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT assignment_id, assignment_title, due_date, subject_id
                    FROM sgs_assignment_master
                    WHERE assignment_id = %s
                      AND (%s::bigint IS NULL OR class_id = %s)
                      AND COALESCE(record_status, 'Active') = 'Active'
                    LIMIT 1;
                    """,
                    (payload.assignment_id, student["class_id"], student["class_id"]),
                )
                assignment = await cursor.fetchone()
                if assignment is None:
                    raise HTTPException(status_code=404, detail="Assignment not found.")

                await cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0));",
                    (f"assignment-submission:{payload.assignment_id}:{student['student_id']}",),
                )
                await cursor.execute(
                    """
                    SELECT assignment_result_id
                    FROM sgs_assignment_results
                    WHERE assignment_id = %s
                      AND student_id = %s
                      AND UPPER(COALESCE(record_status, 'ACTIVE')) = 'ACTIVE'
                    LIMIT 1;
                    """,
                    (payload.assignment_id, student["student_id"]),
                )
                existing_result = await cursor.fetchone()

                bucket = (os.getenv("AWS_S3_BUCKET_NAME") or "").strip()
                if not bucket:
                    raise HTTPException(status_code=500, detail="Assignment storage bucket is not configured.")

                content_type = payload.file_type or "application/octet-stream"
                object_key = f"submissions/{payload.assignment_id}/{student['student_id']}/{uuid4().hex}"
                s3 = get_s3_client()
                try:
                    await run_in_threadpool(
                        s3.put_object,
                        Bucket=bucket,
                        Key=object_key,
                        Body=file_bytes,
                        ContentType=content_type,
                    )
                except (BotoCoreError, ClientError) as error:
                    logger.exception("Unable to upload assignment submission to S3")
                    raise HTTPException(status_code=502, detail="Unable to store assignment file.") from error
                uploaded_key = object_key
                storage_url = f"s3://{bucket}/{object_key}"

                if existing_result:
                    await cursor.execute(
                        """
                        UPDATE sgs_assignment_results
                        SET status = 'Submitted',
                            submitted_at = CURRENT_TIMESTAMP,
                            submitted_file_name = %s,
                            submitted_file_type = %s,
                            submitted_file_size = %s,
                            submitted_file_s3_url = %s,
                            submitted_file_content = NULL,
                            modified_datetime = CURRENT_TIMESTAMP,
                            modified_user_id = %s
                        WHERE assignment_result_id = %s
                        RETURNING assignment_result_id, submitted_at, submitted_file_name, submitted_file_size;
                        """,
                        (
                            payload.file_name,
                            content_type,
                            payload.file_size,
                            storage_url,
                            str(student["student_id"]),
                            existing_result["assignment_result_id"],
                        ),
                    )
                else:
                    await cursor.execute(
                        """
                        INSERT INTO sgs_assignment_results (
                            assignment_id,
                            student_id,
                            subject_id,
                            class_name,
                            assignment_title,
                            status,
                            due_date,
                            submitted_at,
                            submitted_file_name,
                            submitted_file_type,
                            submitted_file_size,
                            submitted_file_s3_url,
                            created_user_id
                        )
                        VALUES (%s, %s, %s, %s, %s, 'Submitted', %s, CURRENT_TIMESTAMP, %s, %s, %s, %s, %s)
                        RETURNING assignment_result_id, submitted_at, submitted_file_name, submitted_file_size;
                        """,
                        (
                            payload.assignment_id,
                            student["student_id"],
                            assignment.get("subject_id"),
                            student.get("class_name"),
                            assignment.get("assignment_title"),
                            assignment.get("due_date"),
                            payload.file_name,
                            content_type,
                            payload.file_size,
                            storage_url,
                            str(student["student_id"]),
                        ),
                    )

                saved_submission = await cursor.fetchone()
            commit_started = True
            await connection.commit()
    except HTTPException:
        raise
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(
            status_code=500,
            detail="Assignment tables are missing. Confirm sgs_assignment_master and sgs_assignment_results exist.",
        ) from error
    except psycopg.Error as error:
        raise HTTPException(status_code=500, detail="Unable to save assignment submission.") from error

    finally:
        # Once commit has been attempted, the result may be durable even if the connection fails.
        if uploaded_key is not None and not commit_started:
            try:
                await run_in_threadpool(s3.delete_object, Bucket=bucket, Key=uploaded_key)
            except (BotoCoreError, ClientError):
                logger.exception("Unable to clean up an uncommitted assignment upload")

    return {
        "submitted": True,
        "student_id": student["student_id"],
        "assignment_id": payload.assignment_id,
        "submission": saved_submission,
    }


@app.get("/classes")
async def get_classes(email: str = Query(..., min_length=3, max_length=150)):
    student = await fetch_student_with_class(email)
    query = """
        SELECT
            class_id,
            class_name,
            section_name,
            academic_year
        FROM sgs_class_master
        WHERE class_id = %s
          AND NULLIF(BTRIM(class_name), '') IS NOT NULL
        ORDER BY class_name, section_name, class_id;
    """

    try:
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(query, (student["class_id"],))
                classes = await cursor.fetchall()
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(
            status_code=500,
            detail="Class master table is missing. Confirm sgs_class_master exists.",
        ) from error
    except psycopg.Error as error:
        raise HTTPException(status_code=500, detail="Unable to fetch classes.") from error

    return {"classes": classes}


@app.get("/subjects")
async def get_subjects(
    class_id: int = Query(..., ge=1),
    email: str = Query(..., min_length=3, max_length=150),
):
    student = await fetch_student_with_class(email)
    if class_id != student["class_id"]:
        raise HTTPException(status_code=403, detail="This class is not assigned to the logged-in student.")
    query = """
        SELECT DISTINCT
            subject_id,
            subject_name,
            subject_code
        FROM sgs_subject_master
        WHERE subject_id IS NOT NULL
          AND NULLIF(BTRIM(subject_name), '') IS NOT NULL
          AND class_id = %s
        ORDER BY subject_name;
    """

    try:
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(query, (class_id,))
                subjects = await cursor.fetchall()
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(
            status_code=500,
            detail="Subject master table is missing. Confirm sgs_subject_master exists.",
        ) from error
    except psycopg.Error as error:
        raise HTTPException(status_code=500, detail="Unable to fetch subjects.") from error

    return {"subjects": subjects}


# This predicate is shared by the chapter picker, viewer and question generators.
ACTIVE_CHAPTER_FILE = """
    UPPER(BTRIM(metadata.entity_type)) = 'CHAPTER_STUDY_MATERIAL'
    AND LOWER(COALESCE(metadata.record_status, 'Active')) = 'active'
    AND NULLIF(BTRIM(metadata.file_url), '') IS NOT NULL
"""
ACTIVE_CHAPTER_PDF = ACTIVE_CHAPTER_FILE + """
    AND LOWER(COALESCE(NULLIF(BTRIM(metadata.file_name), ''),
        SPLIT_PART(SPLIT_PART(BTRIM(metadata.file_url), '?', 1), '#', 1))) LIKE '%%.pdf'
"""


@app.get("/chapter-content-list")
async def get_chapter_content_list(
    class_id: int = Query(..., ge=1),
    subject_id: int = Query(..., ge=1),
    email: str = Query(..., min_length=3, max_length=150),
    study_material_only: bool = False,
    textbooks: bool = False,
):
    student = await fetch_student_with_class(email)
    if class_id != student["class_id"]:
        raise HTTPException(403, "This class is not assigned to the logged-in student.")
    file_filter = ACTIVE_CHAPTER_FILE if study_material_only else ACTIVE_CHAPTER_PDF
    query = f"""
        SELECT c.chapter_id, c.chapter_name AS content_title
        FROM sgs_chapter_master c
        JOIN sgs_subject_master s ON s.subject_id = c.subject_id
        WHERE s.class_id = %s AND c.subject_id = %s
          AND LOWER(COALESCE(c.record_status, 'Active')) = 'active'
          AND NULLIF(BTRIM(c.chapter_name), '') IS NOT NULL
          AND EXISTS (
              SELECT 1 FROM sgs_file_storage_metadata metadata
              WHERE metadata.entity_id = c.chapter_id AND {file_filter}
                AND (NOT %s OR metadata.is_textbook)
                AND (NOT %s OR NOT metadata.is_textbook)
          )
        ORDER BY c.chapter_no NULLS LAST, c.chapter_id;
    """
    try:
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(query, (class_id, subject_id, textbooks, study_material_only))
                chapters = await cursor.fetchall()
    except psycopg.Error as error:
        logger.exception("Unable to fetch chapters")
        raise HTTPException(500, "Unable to fetch chapters.") from error
    return {"chapters": chapters}


@app.get("/study-materials")
async def get_study_materials(
    chapter_id: int | None = Query(None, ge=1),
    subject_id: int | None = Query(None, ge=1),
    email: str = Query(..., min_length=3, max_length=150),
):
    if (chapter_id is None) == (subject_id is None):
        raise HTTPException(422, "Select a subject or a chapter.")
    student = await fetch_student_with_class(email)
    query = """
        SELECT
            metadata.file_id,
            metadata.file_name,
            metadata.file_url,
            metadata.created_at,
            chapter.chapter_id,
            chapter.chapter_name AS content_title
        FROM sgs_chapter_master chapter
        JOIN sgs_subject_master subject ON subject.subject_id = chapter.subject_id
        INNER JOIN sgs_file_storage_metadata metadata
          ON metadata.entity_id = chapter.chapter_id
         AND UPPER(BTRIM(metadata.entity_type)) = %s
        WHERE subject.class_id = %s
          AND (%s::bigint IS NULL OR chapter.chapter_id = %s)
          AND (%s::bigint IS NULL OR chapter.subject_id = %s)
          AND LOWER(COALESCE(chapter.record_status, 'Active')) = 'active'
          AND LOWER(COALESCE(metadata.record_status, 'Active')) = 'active'
          AND NULLIF(BTRIM(metadata.file_url), '') IS NOT NULL
          AND NOT metadata.is_textbook
        ORDER BY metadata.created_at DESC NULLS LAST, metadata.file_id DESC;
    """

    try:
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    query,
                    (STUDY_MATERIAL_ENTITY_TYPE, student["class_id"], chapter_id, chapter_id, subject_id, subject_id),
                )
                rows = await cursor.fetchall()
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(
            status_code=500,
            detail="File metadata table is missing. Confirm sgs_file_storage_metadata exists.",
        ) from error
    except psycopg.Error as error:
        raise HTTPException(status_code=500, detail="Unable to fetch study materials.") from error

    materials = []
    try:
        for row in rows:
            view_url, download_url = await run_in_threadpool(create_material_urls,
                row["file_url"],
                row["file_name"],
            )
            mime_type = mimetypes.guess_type(row["file_name"] or "")[0]
            can_preview = mime_type in {
                "application/pdf", "text/plain", "image/png", "image/jpeg",
                "image/gif", "image/webp", "image/bmp", "image/avif",
            }
            materials.append(
                {
                    "file_id": row["file_id"],
                    "chapter_id": row["chapter_id"],
                    "content_title": row["content_title"],
                    "file_name": row["file_name"],
                    "content_type": Path(row["file_name"] or "").suffix.lstrip(".").upper() or "File",
                    "view_url": view_url if can_preview else None,
                    "download_url": download_url,
                    "created_at": row["created_at"],
                }
            )
    except ValueError as error:
        raise HTTPException(status_code=500, detail=str(error)) from error
    except (BotoCoreError, ClientError) as error:
        raise HTTPException(
            status_code=502,
            detail="Unable to create secure S3 links for the study material.",
        ) from error

    return {"materials": materials}


@app.get("/quiz-chapters")
async def get_quiz_chapters(
    email: str = Query(..., min_length=3, max_length=150),
    subject_id: int | None = Query(default=None, ge=1),
):
    student = await fetch_student_with_class(email)
    query = f"""
        SELECT chapter.chapter_id, chapter.chapter_name AS content_title
        FROM sgs_chapter_master chapter
        JOIN sgs_subject_master subject ON subject.subject_id = chapter.subject_id
        WHERE subject.class_id = %s
          AND (%s::bigint IS NULL OR chapter.subject_id = %s)
          AND NULLIF(BTRIM(chapter.chapter_name), '') IS NOT NULL
          AND LOWER(COALESCE(chapter.record_status, 'Active')) = 'active'
          AND EXISTS (
              SELECT 1 FROM sgs_file_storage_metadata metadata
              WHERE metadata.entity_id = chapter.chapter_id AND {ACTIVE_CHAPTER_PDF}
          )
        ORDER BY chapter.chapter_no NULLS LAST, chapter.chapter_id;
    """

    try:
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(query, (student["class_id"], subject_id, subject_id))
                chapters = await cursor.fetchall()
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(
            status_code=500,
            detail="Chapter tables are missing. Confirm chapter master and file metadata tables exist.",
        ) from error
    except psycopg.Error as error:
        raise HTTPException(status_code=500, detail="Unable to fetch quiz chapters.") from error

    return {"chapters": chapters}


@app.get("/notices")
async def get_notices(
    student_class: str | None = Query(default=None, min_length=1),
):
    if student_session_id.get() is not None:
        student_class = (await fetch_current_student_record())["class_name"]
    filters = ["COALESCE(record_status, 'Active') = 'Active'"]
    params: list[str] = []

    if student_class is not None:
        filters.append(
            "(applicable_class IS NULL OR BTRIM(applicable_class) = '' OR LOWER(applicable_class) IN ('all', LOWER(%s)))"
        )
        params.append(student_class.strip())

    query = f"""
        SELECT
            notice_id,
            notice_title,
            notice_text,
            notice_date,
            applicable_class,
            posted_by,
            created_datetime
        FROM sgs_notice_board
        WHERE {' AND '.join(filters)}
        ORDER BY
            notice_date DESC NULLS LAST,
            created_datetime DESC NULLS LAST,
            notice_id DESC
        LIMIT 10;
    """

    try:
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(query, params)
                notices = await cursor.fetchall()
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(
            status_code=500,
            detail="Notice board table is missing. Confirm sgs_notice_board exists.",
        ) from error
    except psycopg.Error as error:
        raise HTTPException(status_code=500, detail="Unable to fetch notices.") from error

    return {"notices": notices}


@app.get("/notifications")
async def get_notifications(request: IncomingRequest):
    assignment_query = """
        SELECT
            a.assignment_id,
            a.assignment_title,
            a.assignment_text,
            a.created_datetime,
            a.due_date,
            a.class_id,
            a.subject_id,
            a.chapter_id,
            s.subject_name,
            c.chapter_name
        FROM sgs_assignment_master a
        LEFT JOIN sgs_subject_master s ON s.subject_id = a.subject_id
        LEFT JOIN sgs_chapter_master c ON c.chapter_id = a.chapter_id
        WHERE a.class_id = %s
          AND COALESCE(a.record_status, 'Active') = 'Active'
          AND a.due_date IS NOT NULL
          AND a.due_date <= %s
        ORDER BY a.created_datetime DESC NULLS LAST, a.assignment_id DESC
        LIMIT 12;
    """
    notices_query = """
        SELECT
            notice_id,
            notice_title,
            notice_text,
            notice_date,
            applicable_class,
            posted_by,
            created_datetime,
            COALESCE(is_read, false) AS is_read
        FROM sgs_notice_board
        WHERE COALESCE(record_status, 'Active') = 'Active'
          AND (
            applicable_class IS NULL
            OR BTRIM(applicable_class) = ''
            OR LOWER(applicable_class) IN ('all', LOWER(%s))
          )
        ORDER BY
            created_datetime DESC NULLS LAST,
            notice_id DESC
        LIMIT 10;
    """
    results_query = """
        SELECT
            assessment.assessment_id,
            assessment.title,
            assessment.assessment_type,
            assessment.assessment_date,
            assessment.subject,
            assessment.max_marks,
            result.marks_obtained,
            result.percentage,
            result.created_at AS result_created_at,
            COALESCE(result.is_absent, false) AS is_absent
        FROM sgs_assessment_results result
        INNER JOIN sgs_assessments assessment
          ON assessment.assessment_id = result.assessment_id
        WHERE result.student_id = %s
          AND COALESCE(result.record_status, 'Active') = 'Active'
          AND COALESCE(assessment.record_status, 'Active') = 'Active'
        ORDER BY result.created_at DESC NULLS LAST, assessment.assessment_id DESC
        LIMIT 10;
    """
    read_status_query = """
        SELECT notification_type, source_id
        FROM sgs_student_notification_status
        WHERE student_id = %s
          AND read_at IS NOT NULL;
    """

    try:
        student = await fetch_current_student_record(await get_verified_student_identity(request))
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(assignment_query, (student["class_id"], date.today() + timedelta(days=7)))
                assignment_rows = await cursor.fetchall()

                await cursor.execute(notices_query, (student["class_name"],))
                notice_rows = await cursor.fetchall()
                await cursor.execute(results_query, (student["student_id"],))
                result_rows = await cursor.fetchall()
                try:
                    await cursor.execute(read_status_query, (student["student_id"],))
                    read_notification_keys = {
                        (row["notification_type"], int(row["source_id"]))
                        for row in await cursor.fetchall()
                    }
                except psycopg.errors.UndefinedTable:
                    # Keep notifications visible during a rolling deployment if
                    # migration 004 has not reached the database yet. Read-state
                    # persistence becomes active as soon as the table exists.
                    await connection.rollback()
                    read_notification_keys = set()
    except HTTPException:
        raise
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(
            status_code=500,
            detail="Notification source table is missing. Confirm student, assignment, subject, chapter, and notice tables exist.",
        ) from error
    except psycopg.Error as error:
        raise HTTPException(status_code=500, detail="Unable to fetch notifications.") from error

    assignments = []
    for row in assignment_rows:
        status = get_due_status(row.get("due_date"))
        assignments.append(
            {
                "type": "assignment",
                "id": f"assignment-{row['assignment_id']}",
                "created_at": row.get("created_datetime"),
                "assignment_id": row["assignment_id"],
                "source_id": row["assignment_id"],
                "title": row.get("assignment_title") or "Assignment",
                "body": row.get("assignment_text") or "",
                "due_date": row.get("due_date"),
                "class_id": row.get("class_id"),
                "subject_id": row.get("subject_id"),
                "chapter_id": row.get("chapter_id"),
                "subject_name": row.get("subject_name"),
                "chapter_name": row.get("chapter_name"),
                "status": status["label"],
                "priority": status["priority"],
                "days_left": status["days_left"],
                "is_countable": status["is_countable"],
                "is_read": ("assignment", int(row["assignment_id"])) in read_notification_keys,
            }
        )

    assignment_alert_error = None
    try:
        assignments = await apply_ai_assignment_messages(assignments, student.get("student_email"))
    except RuntimeError as error:
        assignments = []
        assignment_alert_error = str(error)

    notices = [
        {
            "type": "notice",
            "id": f"notice-{notice['notice_id']}",
            "created_at": notice.get("created_datetime"),
            "notice_id": notice["notice_id"],
            "source_id": notice["notice_id"],
            "title": notice.get("notice_title") or "Notice",
            "message": notice.get("notice_text") or "-",
            "notice_date": notice.get("notice_date"),
            "applicable_class": notice.get("applicable_class") or "All",
            "is_read": ("notice", int(notice["notice_id"])) in read_notification_keys,
            "priority": "low",
            "is_countable": not bool(notice.get("is_read")),
        }
        for notice in notice_rows
    ]
    results = [
        {
            "type": "result",
            "id": f"result-{result['assessment_id']}",
            "created_at": result.get("result_created_at"),
            "source_id": result["assessment_id"],
            "assessment_id": result["assessment_id"],
            "title": result.get("title") or result.get("assessment_type") or "Assessment Result",
            "message": "Absent" if result.get("is_absent") else f"Score: {float(result.get('marks_obtained') or 0):g} / {float(result.get('max_marks') or 0):g}",
            "assessment_type": result.get("assessment_type"),
            "assessment_date": result.get("assessment_date"),
            "subject": result.get("subject"),
            "percentage": None if result.get("is_absent") else float(result.get("percentage") or 0),
            "is_absent": bool(result.get("is_absent")),
            "is_read": ("result", int(result["assessment_id"])) in read_notification_keys,
            "priority": "low",
            "is_countable": True,
        }
        for result in result_rows
    ]
    assignments = newest_notifications(assignments)
    notices = newest_notifications(notices)
    results = newest_notifications(results)
    notifications = newest_notifications([*assignments, *notices, *results])
    count = sum(1 for item in notifications if item.get("is_countable") and not item.get("is_read"))

    return {
        "student": student,
        "count": count,
        "assignments": assignments,
        "notices": notices,
        "results": results,
        "notifications": notifications,
        "assignment_alert_error": assignment_alert_error,
    }


@app.post("/notifications/read")
async def mark_notifications_read(payload: NotificationReadInput, request: IncomingRequest):
    student = await fetch_current_student_record(await get_verified_student_identity(request))
    parsed_notifications = []
    for notification_id in payload.notification_ids:
        notification_type, separator, source_id = notification_id.partition("-")
        if separator and notification_type in {"notice", "assignment", "result"} and source_id.isdigit():
            parsed_notifications.append((notification_type, int(source_id)))

    if not parsed_notifications:
        return {"marked_read": 0}

    query = """
        INSERT INTO sgs_student_notification_status (
            student_id,
            notification_type,
            source_id,
            first_seen_at,
            read_at
        )
        VALUES (%s, %s, %s, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        ON CONFLICT (student_id, notification_type, source_id)
        DO UPDATE SET read_at = CURRENT_TIMESTAMP;
    """
    try:
        async with get_connection() as connection:
            async with connection.cursor() as cursor:
                await cursor.executemany(
                    query,
                    [(student["student_id"], notification_type, source_id) for notification_type, source_id in parsed_notifications],
                )
            await connection.commit()
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(status_code=500, detail="Student notification status table is missing. Run migration 004.") from error
    except psycopg.Error as error:
        raise HTTPException(status_code=500, detail="Unable to update notification read status.") from error

    return {"marked_read": len(parsed_notifications)}


@app.get("/help-support")
async def get_help_support():
    query = """
        SELECT
            help_id,
            category,
            question,
            answer,
            support_email,
            support_phone,
            display_order
        FROM sgs_help_support
        WHERE COALESCE(record_status, 'Active') = 'Active'
          AND COALESCE(is_active, true) = true
        ORDER BY display_order ASC, help_id ASC;
    """

    try:
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(query)
                items = await cursor.fetchall()
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(
            status_code=500,
            detail="Help and support table is missing. Confirm sgs_help_support exists.",
        ) from error
    except psycopg.Error as error:
        raise HTTPException(status_code=500, detail="Unable to fetch help and support information.") from error

    support_email = next((item["support_email"] for item in items if item.get("support_email")), None)
    support_phone = next((item["support_phone"] for item in items if item.get("support_phone")), None)
    return {"support_email": support_email, "support_phone": support_phone, "items": items}


def normalize_quiz_questions(raw_questions) -> list[dict]:
    if not isinstance(raw_questions, list):
        raise ValueError("Quiz response must include a quiz array.")

    questions = []
    seen_questions: set[str] = set()
    for raw_item in raw_questions:
        if not isinstance(raw_item, dict):
            continue

        question = str(raw_item.get("question") or "").strip()
        options = raw_item.get("options")
        answer = raw_item.get("answer")
        explanation = str(raw_item.get("explanation") or "").strip()

        if not question or not isinstance(options, list):
            continue

        cleaned_options = [str(option).strip() for option in options if str(option).strip()]
        if len(cleaned_options) != 4:
            continue

        answer_index = None
        if isinstance(answer, int) and 0 <= answer < len(cleaned_options):
            answer_index = answer
        elif isinstance(answer, str):
            normalized_answer = answer.strip().casefold()
            for index, option in enumerate(cleaned_options):
                if option.casefold() == normalized_answer:
                    answer_index = index
                    break
            if answer_index is None:
                compact_answer = normalized_answer.replace("option", "").strip(" .):-")
                if compact_answer in {"a", "b", "c", "d"}:
                    answer_index = ord(compact_answer) - ord("a")
                elif compact_answer in {"1", "2", "3", "4"}:
                    answer_index = int(compact_answer) - 1

        if answer_index is None:
            continue

        question_key = " ".join(question.casefold().split())
        if question_key in seen_questions:
            continue
        seen_questions.add(question_key)

        questions.append(
            {
                "question": question,
                "options": cleaned_options,
                "answer": answer_index,
                "explanation": explanation,
            }
        )

    if not questions:
        raise ValueError("No valid quiz questions were generated.")

    return questions


async def fetch_chapter_for_quiz(chapter_id: int, class_id: int) -> dict:
    query = """
        SELECT chapter.chapter_id, chapter.subject_id, subject.subject_name,
               COALESCE(NULLIF(BTRIM(chapter.chapter_name), ''), 'Chapter') AS chapter_title
        FROM sgs_chapter_master chapter
        JOIN sgs_subject_master subject ON subject.subject_id = chapter.subject_id
        WHERE chapter.chapter_id = %s AND subject.class_id = %s
          AND LOWER(COALESCE(chapter.record_status, 'Active')) = 'active';
    """

    try:
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(query, (chapter_id, class_id))
                chapter = await cursor.fetchone()
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(
            status_code=500,
            detail="Chapter master or subject master table is missing.",
        ) from error
    except psycopg.Error as error:
        raise HTTPException(status_code=500, detail="Unable to fetch chapter.") from error

    if chapter is None:
        raise HTTPException(status_code=404, detail="Chapter not found.")

    return chapter


async def fetch_quiz_study_material_parts(chapter_id: int) -> tuple[list[dict], list[str]]:
    """Load a bounded set of chapter PDFs for Gemini's native document input."""
    query = f"""
        SELECT COALESCE(NULLIF(BTRIM(metadata.file_name), ''),
                        regexp_replace(split_part(split_part(metadata.file_url, '?', 1), '#', 1), '^.*/', '')) AS file_name,
               metadata.file_url
        FROM sgs_file_storage_metadata metadata
        WHERE metadata.entity_id = %s AND {ACTIVE_CHAPTER_PDF}
        ORDER BY metadata.created_at DESC NULLS LAST, metadata.file_id DESC
        LIMIT 3;
    """

    try:
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(query, (chapter_id,))
                rows = await cursor.fetchall()
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(
            status_code=500,
            detail="File metadata table is missing. Confirm sgs_file_storage_metadata exists.",
        ) from error
    except psycopg.Error as error:
        raise HTTPException(status_code=500, detail="Unable to fetch quiz study materials.") from error

    parts: list[dict] = []
    source_files: list[str] = []
    total_bytes = 0
    max_total_bytes = 18 * 1024 * 1024

    try:
        client = await run_in_threadpool(get_s3_client)
        configured_bucket = (os.getenv("AWS_S3_BUCKET_NAME") or "").strip()
        for row in rows:
            bucket, object_key = parse_s3_location(row["file_url"])
            if configured_bucket and bucket != configured_bucket:
                raise ValueError("Study material metadata points to a different S3 bucket.")
            response = await run_in_threadpool(client.get_object, Bucket=bucket, Key=object_key)
            file_bytes = await run_in_threadpool(response["Body"].read, max_total_bytes - total_bytes + 1)
            if not file_bytes or total_bytes + len(file_bytes) > max_total_bytes:
                continue

            total_bytes += len(file_bytes)
            parts.append(
                {
                    "inline_data": {
                        "mime_type": "application/pdf",
                        "data": base64.b64encode(file_bytes).decode("ascii"),
                    }
                }
            )
            source_files.append(row["file_name"])
    except ValueError as error:
        raise HTTPException(status_code=500, detail=str(error)) from error
    except (BotoCoreError, ClientError) as error:
        raise HTTPException(status_code=502, detail="Unable to read quiz study materials from S3.") from error

    return parts, source_files


def practice_questions(questions):
    return [{"question": item["question"], "options": item["options"]} for item in questions]


async def create_practice_test(student, chapter, test_type, questions, duration):
    async with get_connection() as connection:
        async with connection.cursor() as cursor:
            await cursor.execute(
                """INSERT INTO sgs_student_saved_tests
                   (student_id, chapter_id, subject_id, chapter_title, test_type, questions, duration_minutes)
                   VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING test_id""",
                (student["student_id"], chapter["chapter_id"], chapter["subject_id"], chapter["chapter_title"],
                 test_type, Jsonb(questions), duration),
            )
            test_id = (await cursor.fetchone())[0]
        await connection.commit()
    return test_id


async def get_practice_test(student_id, test_id, test_type):
    async with get_connection() as connection:
        async with connection.cursor(row_factory=dict_row) as cursor:
            await cursor.execute(
                """SELECT test_id, chapter_id, chapter_title, test_type, questions, duration_minutes, saved_at, saved_progress
                   FROM sgs_student_saved_tests WHERE test_id = %s AND student_id = %s AND test_type = %s""",
                (test_id, student_id, test_type),
            )
            test = await cursor.fetchone()
    if test is None:
        raise HTTPException(404, "Test not found.")
    return test


@app.get("/practice-attempt-history/{test_type}")
async def list_practice_attempt_history(test_type: Literal["quiz", "mock"], request: IncomingRequest):
    student = await fetch_current_student_record(await get_verified_student_identity(request))
    if test_type == "quiz":
        query = """
            SELECT r.response_id AS attempt_id, r.chapter_id, c.chapter_name,
                   COALESCE(s.subject_name, 'Unknown subject') AS subject_name,
                   r.completed_at AS attempted_at, r.score, r.total_marks
            FROM sgs_quiz_response r
            LEFT JOIN sgs_chapter_master c ON c.chapter_id = r.chapter_id
            LEFT JOIN sgs_subject_master s ON s.subject_id = COALESCE(r.subject_id, c.subject_id)
            WHERE r.student_id = %s AND r.completed_flag
              AND LOWER(COALESCE(r.record_status, 'Active')) = 'active'
            ORDER BY r.completed_at DESC NULLS LAST, r.response_id DESC
        """
    else:
        query = """
            SELECT r.result_id AS attempt_id, a.chapter_id, c.chapter_name,
                   COALESCE(NULLIF(BTRIM(a.subject), ''), s.subject_name, 'Unknown subject') AS subject_name,
                   a.assessment_date AS attempted_at, r.marks_obtained AS score, a.max_marks AS total_marks
            FROM sgs_assessment_results r
            JOIN sgs_assessments a USING (assessment_id)
            LEFT JOIN sgs_chapter_master c ON c.chapter_id = a.chapter_id
            LEFT JOIN sgs_subject_master s ON s.subject_id = c.subject_id
            WHERE r.student_id = %s AND a.mock_attempt_id IS NOT NULL
              AND LOWER(COALESCE(r.record_status, 'Active')) = 'active'
              AND LOWER(COALESCE(a.record_status, 'Active')) = 'active'
            ORDER BY a.assessment_date DESC NULLS LAST, r.result_id DESC
        """
    async with get_connection() as connection:
        async with connection.cursor(row_factory=dict_row) as cursor:
            await cursor.execute(query, (student["student_id"],))
            return {"items": await cursor.fetchall()}


@app.get("/saved-practice/{test_type}")
async def list_saved_practice(test_type: Literal["quiz", "mock"], request: IncomingRequest):
    student = await fetch_student_with_class(await get_verified_student_identity(request))
    async with get_connection() as connection:
        async with connection.cursor(row_factory=dict_row) as cursor:
            await cursor.execute(
                """WITH attempts AS (
                      SELECT saved_test_id AS test_id, score, total_marks, completed_at AS date
                      FROM sgs_quiz_response
                      WHERE student_id = %s AND completed_flag AND record_status = 'Active'
                        AND saved_test_id IS NOT NULL
                      UNION ALL
                      SELECT a.saved_test_id, r.marks_obtained, a.max_marks, a.assessment_date
                      FROM sgs_assessments a JOIN sgs_assessment_results r USING (assessment_id)
                      WHERE r.student_id = %s AND r.record_status = 'Active'
                        AND a.record_status = 'Active' AND a.saved_test_id IS NOT NULL
                   )
                   SELECT t.test_id, t.chapter_title, s.subject_name, t.duration_minutes, t.saved_at,
                          COALESCE((SELECT jsonb_agg(jsonb_build_object(
                              'score', a.score, 'total_marks', a.total_marks, 'date', a.date
                          ) ORDER BY a.date DESC) FROM attempts a WHERE a.test_id = t.test_id),
                          '[]'::jsonb) AS attempts
                   FROM sgs_student_saved_tests t
                   LEFT JOIN sgs_subject_master s ON s.subject_id = t.subject_id
                   WHERE t.student_id = %s AND t.test_type = %s AND t.saved_at IS NOT NULL
                   ORDER BY t.saved_at DESC, t.test_id DESC""",
                (student["student_id"], student["student_id"], student["student_id"], test_type),
            )
            return {"items": await cursor.fetchall()}


@app.put("/saved-practice/{test_type}/{test_id}")
async def save_practice(
    test_type: Literal["quiz", "mock"], test_id: int, request: IncomingRequest,
    payload: SavedPracticeProgress | None = None,
):
    student = await fetch_student_with_class(await get_verified_student_identity(request))
    if payload is not None:
        test = await get_practice_test(student["student_id"], test_id, test_type)
        questions = test["questions"]
        if len(payload.answers) != len(questions) or any(
            answer is not None and not 0 <= answer < len(question["options"])
            for answer, question in zip(payload.answers, questions)
        ):
            raise HTTPException(422, "Invalid saved answers.")
    progress = Jsonb(payload.model_dump()) if payload is not None else None
    async with get_connection() as connection:
        async with connection.cursor() as cursor:
            await cursor.execute(
                """UPDATE sgs_student_saved_tests SET saved_at = CURRENT_TIMESTAMP,
                       saved_progress = COALESCE(%s, saved_progress)
                   WHERE test_id = %s AND student_id = %s AND test_type = %s""",
                (progress, test_id, student["student_id"], test_type),
            )
            if not cursor.rowcount:
                raise HTTPException(404, "Test not found.")
        await connection.commit()
    return {"saved": True}


@app.get("/saved-practice/{test_type}/{test_id}")
async def open_practice(test_type: Literal["quiz", "mock"], test_id: int, request: IncomingRequest):
    student = await fetch_student_with_class(await get_verified_student_identity(request))
    test = await get_practice_test(student["student_id"], test_id, test_type)
    await fetch_chapter_for_quiz(test["chapter_id"], student["class_id"])
    result = {
        "test_id": test_id, "chapter_id": test["chapter_id"], "chapter_title": test["chapter_title"],
        "duration_minutes": test["duration_minutes"], "quiz": practice_questions(test["questions"]),
        "saved_progress": test["saved_progress"],
    }
    if test_type == "mock":
        result["attempt_token"] = create_attempt(student["student_id"], test["chapter_id"], [], test_id=test_id)
    return result


@app.post("/saved-practice/quiz/{test_id}/submit")
async def submit_practice_quiz(test_id: int, payload: SavedQuizSubmission, request: IncomingRequest):
    identity = await get_verified_student_identity(request)
    student = await fetch_student_with_class(identity)
    test = await get_practice_test(student["student_id"], test_id, "quiz")
    questions = test["questions"]
    if len(payload.answers) != len(questions) or any(not 0 <= value < 4 for value in payload.answers):
        raise HTTPException(422, "Select a valid answer for every question.")
    await fetch_chapter_for_quiz(test["chapter_id"], student["class_id"])
    score = sum(value == question["answer"] for value, question in zip(payload.answers, questions))
    result = await persist_quiz_result(
        QuizResultInput(student_email=identity, chapter_id=test["chapter_id"], score=score * 5,
                        total_marks=len(questions) * 5, percentage=round(score * 100 / len(questions), 2)),
        saved_test_id=test_id, attempt_id=payload.attempt_id,
    )
    return {**result, "quiz": questions}


@app.post("/ai/generate-quiz")
async def generate_ai_quiz(payload: QuizGenerationInput, request: IncomingRequest):
    student = await fetch_student_with_class(await get_verified_student_identity(request))
    chapter = await fetch_chapter_for_quiz(payload.chapter_id, student["class_id"])
    resource_parts, source_files = await fetch_quiz_study_material_parts(payload.chapter_id)
    if not resource_parts:
        raise HTTPException(status_code=404, detail="No readable chapter PDF is available.")

    prompt = f"""
        You are an expert school teacher. Generate {payload.question_count} multiple-choice questions
        from the available study resources for this chapter.

        Use only the attached chapter PDFs to write questions.

        Return only valid JSON in this exact shape:
        {{
          "quiz": [
            {{
              "question": "Question text",
              "options": ["Option A", "Option B", "Option C", "Option D"],
              "answer": "Exact correct option text",
              "explanation": "One short explanation"
            }}
          ]
        }}

        Rules:
        - Use 4 options per question.
        - Make only one option correct.
        - Keep questions clear for a school student.
        - Cover different concepts from the supplied resources and avoid duplicate questions.
        - Do not include markdown or extra text.

    """

    try:
        quiz_data = await gemini_generate_json(
            prompt,
            module_name="Quizzes",
            feature_used="Quiz Generation",
            user_email=payload.user_email,
            resource_parts=resource_parts,
        )
        questions = normalize_quiz_questions(quiz_data.get("quiz"))
    except RuntimeError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error

    questions = questions[:payload.question_count]
    if not questions:
        raise HTTPException(502, "AI did not return valid quiz questions.")
    test_id = await create_practice_test(student, chapter, "quiz", questions, 30)
    return {
        "chapter_id": chapter["chapter_id"],
        "chapter_title": chapter["chapter_title"],
        "resource_count": len(source_files),
        "source_files": source_files,
        "quiz": practice_questions(questions),
        "test_id": test_id,
    }


@app.post("/quiz-results")
async def save_quiz_result(payload: QuizResultInput):
    return await persist_quiz_result(payload)


async def persist_quiz_result(payload: QuizResultInput, saved_test_id: int | None = None, attempt_id: UUID | None = None):
    try:
        student = await fetch_current_student_record(payload.student_email)

        chapter = await fetch_chapter_for_quiz(payload.chapter_id, student["class_id"])

        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT COALESCE(MAX(attempt_count), 0) + 1 AS next_attempt
                    FROM sgs_quiz_response
                    WHERE student_id = %s
                      AND chapter_id = %s
                      AND COALESCE(record_status, 'Active') = 'Active';
                    """,
                    (student["student_id"], payload.chapter_id),
                )
                attempt = await cursor.fetchone()
                attempt_count = int(attempt["next_attempt"] or 1)

                await cursor.execute(
                    """
                    INSERT INTO sgs_quiz_response (
                        student_id,
                        score,
                        completed_flag,
                        created_user_id,
                        record_status,
                        version_no,
                        subject_id,
                        chapter_id,
                        total_marks,
                        percentage,
                        attempt_count,
                        saved_test_id,
                        saved_practice_attempt_id,
                        completed_at
                    )
                    VALUES (%s, %s, true, %s, 'Active', 1, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
                    ON CONFLICT (student_id, saved_practice_attempt_id) DO NOTHING
                    RETURNING response_id, student_id, chapter_id, score, total_marks,
                              percentage, attempt_count, completed_flag, completed_at;
                    """,
                    (
                        student["student_id"],
                        payload.score,
                        str(student["student_id"]),
                        chapter.get("subject_id"),
                        payload.chapter_id,
                        payload.total_marks,
                        payload.percentage,
                        attempt_count,
                        saved_test_id,
                        attempt_id,
                    ),
                )
                saved_result = await cursor.fetchone()
                if saved_result is None:
                    await cursor.execute(
                        """SELECT response_id, student_id, chapter_id, score, total_marks, percentage,
                                  attempt_count, completed_flag, completed_at
                           FROM sgs_quiz_response WHERE student_id = %s
                             AND saved_practice_attempt_id = %s AND saved_test_id = %s""",
                        (student["student_id"], attempt_id, saved_test_id),
                    )
                    saved_result = await cursor.fetchone()
                    if saved_result is None:
                        raise HTTPException(409, "This quiz attempt is already associated with another test.")
            await connection.commit()
    except HTTPException:
        raise
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(
            status_code=500,
            detail="Quiz response or chapter content table is missing.",
        ) from error
    except psycopg.Error as error:
        raise HTTPException(status_code=500, detail="Unable to save quiz result.") from error

    return {"saved": True, "result": saved_result}


@app.get("/quiz-results")
async def get_quiz_results(
    email: str = Query(..., min_length=3, max_length=150),
):
    student = await fetch_current_student_record(email)
    query = """
        SELECT
            response.response_id,
            response.chapter_id,
            response.score,
            response.total_marks,
            response.percentage,
            response.attempt_count,
            response.completed_at,
            COALESCE(
                NULLIF(BTRIM(chapter.chapter_name), ''),
                'Chapter'
            ) AS chapter_title,
            subject.subject_name
        FROM sgs_quiz_response response
        LEFT JOIN sgs_chapter_master chapter ON chapter.chapter_id = response.chapter_id
        LEFT JOIN sgs_subject_master subject ON subject.subject_id = response.subject_id
        WHERE response.student_id = %s
          AND COALESCE(response.completed_flag, true) = true
          AND COALESCE(response.record_status, 'Active') = 'Active'
        ORDER BY response.completed_at DESC NULLS LAST, response.response_id DESC;
    """
    try:
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(query, (student["student_id"],))
                results = await cursor.fetchall()
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(status_code=500, detail="Quiz result tables are missing.") from error
    except psycopg.Error as error:
        raise HTTPException(status_code=500, detail="Unable to fetch quiz results.") from error

    percentages = [float(item.get("percentage") or 0) for item in results]
    return {
        "attempted_count": len(results),
        "average_percentage": round(sum(percentages) / len(percentages), 2) if percentages else 0,
        "latest_result": results[0] if results else None,
        "results": results,
    }


@app.post("/ai/generate-mock-test")
async def generate_ai_mock_test(payload: MockTestGenerationInput, request: IncomingRequest):
    question_count = 5
    identity = await get_verified_student_identity(request)
    signing_key()
    student = await fetch_student_with_class(identity)
    chapter = await fetch_chapter_for_quiz(payload.chapter_id, student["class_id"])
    if not chapter.get("subject_name"):
        raise HTTPException(status_code=409, detail="This chapter has no subject mapping.")
    resource_parts, source_files = await fetch_quiz_study_material_parts(payload.chapter_id)
    if not resource_parts:
        raise HTTPException(status_code=404, detail="No readable chapter PDF is available.")

    prompt = f"""
        You are an expert school examiner. Generate exactly {question_count} multiple-choice
        mock-test questions for the selected chapter: {chapter["chapter_title"]}.

        Use only the attached chapter PDFs to write questions.

        Return only valid JSON in this exact shape:
        {{
          "quiz": [
            {{
              "question": "Question text",
              "options": ["Option A", "Option B", "Option C", "Option D"],
              "answer": "Exact correct option text",
              "explanation": "One short explanation"
            }}
          ]
        }}

        Rules:
        - Return exactly {question_count} questions.
        - Use exactly 4 options per question and make only one option correct.
        - Include 2 easy, 2 medium, and 1 challenging question.
        - Test understanding and application, not only memorization.
        - Every question must test a different concept from this selected chapter.
        - Do not repeat or paraphrase the same question.
        - Do not reuse generic questions that could apply to another chapter.
        - Keep language clear and appropriate for a school student.
        - Do not include markdown or extra text.

    """

    try:
        quiz_data = await gemini_generate_json(
            prompt,
            module_name="Assessments",
            feature_used="Mock Test Generation",
            user_email=identity,
            resource_parts=resource_parts,
            max_output_tokens=6144,
        )
        questions = normalize_quiz_questions(quiz_data.get("quiz"))
    except RuntimeError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error

    if len(questions) < question_count:
        raise HTTPException(
            status_code=502,
            detail="AI did not return exactly 5 valid mock-test questions. Please generate again.",
        )

    questions = questions[:question_count]
    test_id = await create_practice_test(student, chapter, "mock", questions, 15)
    return {
        "chapter_id": chapter["chapter_id"],
        "chapter_title": chapter["chapter_title"],
        "question_count": question_count,
        "duration_minutes": 15,
        "resource_count": len(source_files),
        "source_files": source_files,
        "test_id": test_id,
        "attempt_token": create_attempt(student["student_id"], chapter["chapter_id"], [], test_id=test_id),
        "quiz": practice_questions(questions),
    }


@app.post("/mock-test-results")
async def save_mock_test_result(payload: MockTestResultInput, request: IncomingRequest):
    identity = await get_verified_student_identity(request)
    student = await fetch_student_with_class(identity)
    attempt = read_attempt(payload.attempt_token, student["student_id"])
    if any(answer is not None and not 0 <= answer < 4 for answer in payload.answers):
        raise HTTPException(status_code=422, detail="Invalid answer option.")
    chapter = await fetch_chapter_for_quiz(attempt["chapter"], student["class_id"])
    subject = chapter.get("subject_name")
    if not subject:
        raise HTTPException(status_code=409, detail="This chapter has no subject mapping.")

    test_id = attempt.get("test_id")
    test = await get_practice_test(student["student_id"], test_id, "mock") if test_id else None
    questions = test["questions"] if test else None
    expected_answers = [question["answer"] for question in questions] if test else attempt["answers"]
    score = sum(answer == expected for answer, expected in zip(payload.answers, expected_answers))
    percentage = score * 20
    try:
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """INSERT INTO sgs_assessments
                         (mock_attempt_id, saved_test_id, title, chapter_id, assessment_date, max_marks,
                          class_name, section, class_id, subject, total_students, submitted)
                       VALUES (%s, %s, %s, %s, (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Kolkata')::date,
                               5, %s, %s, %s, %s, 1, 1)
                       ON CONFLICT (mock_attempt_id) DO NOTHING RETURNING assessment_id""",
                    (attempt["attempt"], test_id, f"Mock Test - {subject}", chapter["chapter_id"],
                     student["class_name"], student["section"] or "", student["class_id"], subject),
                )
                assessment = await cursor.fetchone()
                if assessment:
                    await cursor.execute(
                        """INSERT INTO sgs_assessment_results
                             (assessment_id, student_id, roll_number, student_name, marks_obtained, percentage)
                           VALUES (%s, %s, %s, %s, %s, %s)""",
                        (assessment["assessment_id"], student["student_id"], student["roll_no"] or "",
                         student["full_name"], score, percentage),
                    )
                await cursor.execute(
                    """SELECT r.result_id, r.marks_obtained AS score, a.max_marks AS total_marks, r.percentage
                       FROM sgs_assessments a JOIN sgs_assessment_results r USING (assessment_id)
                       WHERE a.mock_attempt_id = %s AND r.student_id = %s""",
                    (attempt["attempt"], student["student_id"]),
                )
                result = await cursor.fetchone()
            if not result:
                raise HTTPException(status_code=409, detail="Mock Test result could not be confirmed.")
            await connection.commit()
    except psycopg.Error as error:
        raise HTTPException(status_code=500, detail="Unable to save Mock Test result.") from error
    return {"result": result, "quiz": questions}


@app.post("/ai/translate-text")
async def translate_text(payload: TextTranslationInput):
    source_language = payload.source_language or "auto-detect"
    source_text = payload.text.strip()[:12000]
    if not source_text:
        raise HTTPException(status_code=400, detail="No text provided for translation.")

    prompt = f"""
        Translate the text into {payload.target_language}.
        Source language: {source_language}.

        Return only valid JSON in this exact shape:
        {{
          "translated_text": "translated text here"
        }}

        Rules:
        - Preserve numbers, names, and school subject terms.
        - Do not add explanations.

        Text:
        {source_text}
    """

    try:
        translation_data = await gemini_generate_json(
            prompt,
            max_output_tokens=3072,
            module_name="AI Translator",
            feature_used="Text Translation",
            user_email=payload.user_email,
        )
    except RuntimeError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error

    translated_text = str(translation_data.get("translated_text") or "").strip()
    if not translated_text:
        raise HTTPException(status_code=502, detail="Gemini returned an empty translation.")

    return {
        "source_language": source_language,
        "target_language": payload.target_language,
        "translated_text": translated_text,
    }


@app.post("/ai/translate-batch")
async def translate_text_batch(payload: TextTranslationBatchInput):
    source_language = payload.source_language or "auto-detect"
    cleaned_texts = [str(text).strip()[:3000] for text in payload.texts if str(text).strip()]
    if not cleaned_texts:
        raise HTTPException(status_code=400, detail="No text provided for translation.")

    prompt = f"""
        Translate each item into {payload.target_language}.
        Source language: {source_language}.

        Return only valid JSON in this exact shape:
        {{
          "translations": ["translation for item 1", "translation for item 2"]
        }}

        Rules:
        - Keep the same number and order of translations as the input list.
        - Preserve numbers, names, and school subject terms.
        - Do not add explanations.

        Input list:
        {json.dumps(cleaned_texts, ensure_ascii=False)}
    """

    try:
        translation_data = await gemini_generate_json(
            prompt,
            max_output_tokens=4096,
            module_name="AI Translator",
            feature_used="Page Translation",
            user_email=payload.user_email,
        )
    except RuntimeError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error

    translations = translation_data.get("translations")
    if not isinstance(translations, list):
        raise HTTPException(status_code=502, detail="Gemini returned an invalid translation list.")

    normalized = [str(item).strip() for item in translations]
    if len(normalized) != len(cleaned_texts):
        raise HTTPException(status_code=502, detail="Gemini returned a mismatched translation list.")

    return {
        "source_language": source_language,
        "target_language": payload.target_language,
        "translations": normalized,
    }


async def build_learning_profile_payload(profile: LearningProfileInput):
    enforce_student_id(profile.student_id)
    classification = classify_reader(
        profile.reading_time_minutes,
        profile.quiz_score,
        profile.retry_count,
        profile.comprehension_score,
    )
    metrics = {
        "reading_time_minutes": profile.reading_time_minutes,
        "quiz_score": profile.quiz_score,
        "retry_count": profile.retry_count,
        "comprehension_score": profile.comprehension_score,
    }
    try:
        path = await get_learning_path_generator().generate_path(
            profile.chapter_title,
            classification,
            metrics,
            user_email=await fetch_student_email(profile.student_id),
        )
    except RuntimeError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error

    return classification, path


async def calculate_performance_summary(student_id: int, subject=None) -> dict:
    rows = await fetch_analysis_rows(student_id, get_connection)
    return summarize_learning_performance(student_id, rows, subject)


async def learning_path_subject(student, subject_id: int) -> dict:
    async with get_connection() as connection:
        async with connection.cursor(row_factory=dict_row) as cursor:
            await cursor.execute("""
                SELECT subject_id, subject_name
                FROM sgs_subject_master
                WHERE subject_id = %s AND class_id = %s
                  AND NULLIF(BTRIM(subject_name), '') IS NOT NULL
            """, (subject_id, student["class_id"]))
            subject = await cursor.fetchone()
    if subject is None:
        raise HTTPException(404, detail="Subject not found in the student's class.")
    return subject


async def learning_path_student(request: IncomingRequest, student_id: int) -> dict:
    identity = await get_verified_student_identity(request)
    student = await fetch_current_student_record(identity)
    if student["student_id"] != student_id:
        raise HTTPException(status_code=403, detail="Student access is required.")
    return student


def _progress_percentage(value, maximum):
    if value is None:
        return None
    numeric_value = float(value)
    numeric_maximum = float(maximum or 0)
    percentage = (numeric_value / numeric_maximum * 100) if numeric_maximum > 0 else numeric_value
    return round(max(0, min(percentage, 100)), 2)


def _average(values):
    available = [float(value) for value in values if value is not None]
    return round(sum(available) / len(available), 2) if available else None


def _weighted_progress(rows):
    scored_rows = [
        row for row in rows
        if float(row.get("max_marks") or 0) > 0
    ]
    obtained = sum(float(row.get("marks_obtained") or 0) for row in scored_rows)
    maximum = sum(float(row["max_marks"]) for row in scored_rows)
    return obtained, maximum, _progress_percentage(obtained, maximum) if maximum else None


@app.get("/student-progress")
async def get_student_progress(
    email: str = Query(..., min_length=1),
    academic_year: str | None = Query(default=None),
    month: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
):
    """Return row-based assessment progress for the logged-in student."""
    student = await fetch_current_student_record(email)
    query = """
        SELECT
            assessment.assessment_id,
            assessment.title,
            assessment.assessment_type,
            assessment.assessment_date,
            assessment.max_marks,
            assessment.class_id,
            assessment.exam_id,
            BTRIM(assessment.subject) AS subject_name,
            exam.exam_name,
            exam.academic_year AS exam_academic_year,
            result.marks_obtained,
            result.percentage,
            COALESCE(result.is_absent, false) AS is_absent
        FROM sgs_assessment_results result
        INNER JOIN sgs_assessments assessment
          ON assessment.assessment_id = result.assessment_id
        LEFT JOIN sgs_exam_master exam
          ON exam.exam_id = assessment.exam_id
        WHERE result.student_id = %s
          AND (assessment.class_id = %s OR assessment.class_id IS NULL)
          AND COALESCE(result.record_status, 'Active') = 'Active'
          AND COALESCE(assessment.record_status, 'Active') = 'Active'
          AND NULLIF(BTRIM(assessment.subject), '') IS NOT NULL
        ORDER BY assessment.assessment_date, assessment.assessment_id;
    """
    try:
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(query, (student["student_id"], student.get("class_id")))
                rows = list(await cursor.fetchall())
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(status_code=500, detail="Assessment or assessment result table is missing.") from error
    except psycopg.Error as error:
        logger.exception("Unable to fetch student progress")
        raise HTTPException(status_code=500, detail="Unable to fetch student progress.") from error

    def row_academic_year(row):
        if row.get("exam_academic_year"):
            return row["exam_academic_year"]
        assessment_date = row.get("assessment_date")
        if not assessment_date:
            return None
        start_year = assessment_date.year if assessment_date.month >= 4 else assessment_date.year - 1
        return f"{start_year}-{str(start_year + 1)[-2:]}"

    academic_years = sorted({row_academic_year(row) for row in rows if row_academic_year(row)}, reverse=True)
    selected_year = academic_year or (academic_years[0] if academic_years else None)
    year_rows = [row for row in rows if selected_year is None or row_academic_year(row) == selected_year]

    month_values = sorted(
        {
            row["assessment_date"].strftime("%Y-%m")
            for row in year_rows
            if row.get("assessment_date") and row.get("exam_id") is None
        },
        reverse=True,
    )
    filtered_rows = [
        row for row in year_rows
        if month is None or (
            row.get("exam_id") is None
            and row.get("assessment_date")
            and row["assessment_date"].strftime("%Y-%m") == month
        )
    ]

    subject_groups = {}
    for row in filtered_rows:
        subject_key = row["subject_name"].lower()
        group = subject_groups.setdefault(subject_key, {
            "subject_name": row["subject_name"],
            "assessments": [],
            "rows": [],
        })
        is_absent = bool(row.get("is_absent"))
        calculated_percentage = None if is_absent else (
            round(float(row["percentage"]), 2)
            if row.get("percentage") is not None
            else _progress_percentage(row.get("marks_obtained"), row.get("max_marks"))
        )
        assessment = {
            "assessment_id": row["assessment_id"],
            "title": row.get("title") or row.get("exam_name") or "Assessment",
            "exam_type": row.get("exam_name") or "Weekly Test (CT)",
            "exam_id": row.get("exam_id"),
            "assessment_date": row["assessment_date"].isoformat() if row.get("assessment_date") else None,
            "marks_obtained": None if is_absent or row.get("marks_obtained") is None else float(row["marks_obtained"]),
            "max_marks": float(row.get("max_marks") or 0),
            "percentage": calculated_percentage,
            "is_absent": is_absent,
        }
        group["assessments"].append(assessment)
        group["rows"].append(row)

    subjects = []
    for group in subject_groups.values():
        subject_obtained, subject_maximum, subject_percentage = _weighted_progress(group["rows"])
        subjects.append({
            "subject_name": group["subject_name"],
            "assessments": group["assessments"],
            "marks_obtained": subject_obtained,
            "max_marks": subject_maximum,
            "overall_percentage": subject_percentage,
        })
    subjects.sort(key=lambda item: item["subject_name"].lower())

    ranked = [subject for subject in subjects if subject["overall_percentage"] is not None]
    strongest = max(ranked, key=lambda item: item["overall_percentage"], default=None)
    improvement = min(ranked, key=lambda item: item["overall_percentage"], default=None)

    monthly_progress = []
    for month_value in sorted(month_values):
        month_rows = [
            row for row in year_rows
            if row.get("exam_id") is None
            and row.get("assessment_date")
            and row["assessment_date"].strftime("%Y-%m") == month_value
        ]
        month_obtained, month_maximum, month_percentage = _weighted_progress(month_rows)
        month_date = datetime.strptime(month_value, "%Y-%m")
        monthly_progress.append({
            "month": month_value,
            "label": month_date.strftime("%B %Y"),
            "marks_obtained": month_obtained,
            "max_marks": month_maximum,
            "average_percentage": month_percentage,
            "absent_count": sum(1 for row in month_rows if row.get("is_absent")),
        })

    overall_obtained, overall_maximum, overall_percentage = _weighted_progress(filtered_rows)

    return {
        "student": student,
        "filters": {
            "academic_years": academic_years,
            "selected_academic_year": selected_year,
            "months": [
                {"value": value, "label": datetime.strptime(value, "%Y-%m").strftime("%B %Y")}
                for value in month_values
            ],
            "selected_month": month,
        },
        "summary": {
            "overall_average": overall_percentage,
            "marks_obtained": overall_obtained,
            "max_marks": overall_maximum,
            "subject_count": len(subjects),
            "completed_assessment_count": sum(1 for row in filtered_rows if not row.get("is_absent") and row.get("marks_obtained") is not None),
            "strongest_subject": strongest["subject_name"] if strongest else None,
            "improvement_subject": improvement["subject_name"] if improvement else None,
        },
        "subjects": subjects,
        "monthly_progress": monthly_progress,
    }


@app.get("/student-performance-summary")
async def get_student_performance_summary(
    request: IncomingRequest,
    student_id: int = Query(..., ge=1),
    subject_id: int | None = Query(None, ge=1),
):
    student = await learning_path_student(request, student_id)
    if subject_id is None:
        return await calculate_performance_summary(student_id)
    subject = await learning_path_subject(student, subject_id)
    return await calculate_performance_summary(student_id, subject)


@app.put("/saved-learning-paths")
async def save_learning_path(payload: SavedLearningPathInput, request: IncomingRequest):
    student = await fetch_student_with_class(await get_verified_student_identity(request))
    subject = await learning_path_subject(student, payload.subject_id)
    async with get_connection() as connection:
        async with connection.cursor(row_factory=dict_row) as cursor:
            path = dict(payload.learning_path)
            path["saved_subject"] = subject["subject_name"]
            await cursor.execute(
                """INSERT INTO sgs_student_learning_profiles
                       (student_id, subject_id, reader_classification, generated_path)
                   VALUES (%s, %s, %s, %s)""",
                (student["student_id"], subject["subject_id"],
                 payload.classification, Jsonb(path)),
            )
        await connection.commit()
    return {"saved": True}


@app.get("/saved-learning-paths")
async def list_learning_paths(request: IncomingRequest):
    student = await fetch_student_with_class(await get_verified_student_identity(request))
    async with get_connection() as connection:
        async with connection.cursor(row_factory=dict_row) as cursor:
            await cursor.execute(
                """SELECT id, chapter_title, reader_classification, generated_path, updated_at
                   FROM sgs_student_learning_profiles WHERE student_id = %s
                     AND generated_path ? 'saved_subject'
                   ORDER BY updated_at DESC, id DESC""",
                (student["student_id"],),
            )
            return {"items": await cursor.fetchall()}


@app.post("/learning-path/generate-overall")
async def generate_overall_learning_path(payload: PerformanceLearningPathInput, request: IncomingRequest):
    student = await learning_path_student(request, payload.student_id)
    subject = await learning_path_subject(student, payload.subject_id) if payload.subject_id else None
    performance = (await calculate_performance_summary(payload.student_id, subject) if subject
                   else await calculate_performance_summary(payload.student_id))
    classification = performance["classification"]
    if classification is None:
        raise HTTPException(409, detail="No graded marks are available yet. Please try again after marks are recorded.")
    metrics = {key: performance[key] for key in LEARNING_TEST_CATEGORIES}
    metrics["overall_score"] = performance["overall_score"]

    try:
        path = await get_learning_path_generator().generate_path(
            subject["subject_name"] if subject else "Overall Performance",
            classification,
            metrics,
            user_email=await fetch_student_email(payload.student_id),
        )
    except RuntimeError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error

    return {
        "student_id": payload.student_id,
        "classification": classification,
        "metrics": metrics,
        "learning_path": path,
        "performance": performance,
    }


@app.post("/ai/generate-study-content")
async def generate_study_content(payload: StudyContentGenerationInput, request: IncomingRequest):
    student = await learning_path_student(request, payload.student_id)
    subject = await learning_path_subject(student, payload.subject_id) if payload.subject_id else None

    query = """
        SELECT
            chapter_content_id,
            content_title,
            full_text_content
        FROM sgs_chapter_content
        WHERE chapter_content_id = %s
          AND class_id = %s
          AND (%s::bigint IS NULL OR subject_id = %s)
          AND full_text_content IS NOT NULL
          AND BTRIM(full_text_content) <> ''
        LIMIT 1;
    """

    try:
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(query, (payload.chapter_content_id, student["class_id"],
                                             payload.subject_id, payload.subject_id))
                chapter = await cursor.fetchone()
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(
            status_code=500,
            detail="Chapter content table is missing. Confirm sgs_chapter_content exists.",
        ) from error
    except psycopg.Error as error:
        raise HTTPException(status_code=500, detail="Unable to fetch chapter content.") from error

    if chapter is None:
        raise HTTPException(status_code=404, detail="Chapter content not found.")

    performance = (await calculate_performance_summary(payload.student_id, subject) if subject
                   else await calculate_performance_summary(payload.student_id))
    classification = performance["classification"]
    if classification is None:
        raise HTTPException(409, detail="No graded marks are available yet. Please try again after marks are recorded.")

    chapter_text = str(chapter["full_text_content"])[:18000]
    prompt = f"""
        You are an expert school teacher. Generate personalized study content for a student.

        Learner type: {classification}
        Chapter title: {chapter["content_title"]}
        Performance metrics for {subject["subject_name"] if subject else "all subjects"}:
        {json.dumps({key: performance[key] for key in [*LEARNING_TEST_CATEGORIES, "overall_score"]})}

        Return only valid JSON in this exact shape:
        {{
          "simple_notes": ["5 to 8 clear bullet notes"],
          "key_terms": [{{"term": "term", "meaning": "short meaning"}}],
          "recap": "short recap paragraph",
          "practice_questions": ["4 to 6 practice questions"]
        }}

        Rules:
        - For Fast Reader, keep notes concise and add challenging practice.
        - For Average Reader, use balanced explanation and checkpoint questions.
        - For Slow Reader, use simple words, smaller points, and easier questions.
        - Use only the chapter content below.

        Chapter content:
        {chapter_text}
    """

    try:
        generated_content = await gemini_generate_json(
            prompt,
            max_output_tokens=4096,
            module_name="AI Learning Path",
            feature_used="Study Content Generation",
            user_email=await fetch_student_email(payload.student_id),
        )
    except RuntimeError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error

    return {
        "student_id": payload.student_id,
        "chapter_content_id": payload.chapter_content_id,
        "chapter_title": chapter["content_title"],
        "classification": classification,
        "performance": performance,
        "generated_content": generated_content,
    }


@app.get("/chapter-content")
async def get_chapter_content(
    chapter_id: int = Query(..., ge=1),
    email: str = Query(..., min_length=3, max_length=150),
    textbooks: bool = False,
):
    student = await fetch_student_with_class(email)
    query = f"""
        SELECT chapter.chapter_id, subject.class_id, chapter.subject_id,
               chapter.chapter_name AS content_title, 'PDF' AS content_format,
               metadata.file_url AS pdf_url, metadata.file_name
        FROM sgs_chapter_master chapter
        JOIN sgs_subject_master subject ON subject.subject_id = chapter.subject_id
        JOIN sgs_file_storage_metadata metadata ON metadata.entity_id = chapter.chapter_id
        WHERE chapter.chapter_id = %s AND subject.class_id = %s
          AND LOWER(COALESCE(chapter.record_status, 'Active')) = 'active'
          AND {ACTIVE_CHAPTER_PDF}
          AND (NOT %s OR metadata.is_textbook)
        ORDER BY metadata.created_at DESC NULLS LAST, metadata.file_id DESC
        LIMIT 1;
    """
    try:
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(query, (chapter_id, student["class_id"], textbooks))
                row = await cursor.fetchone()
    except psycopg.Error as error:
        logger.exception("Unable to fetch chapter PDF")
        raise HTTPException(500, "Unable to fetch chapter PDF.") from error
    if row is None:
        raise HTTPException(404, "No PDF found for this chapter.")
    try:
        file_name = row["file_name"] or f"{row['content_title'] or 'chapter'}.pdf"
        row["view_url"], row["download_url"] = await run_in_threadpool(
            create_material_urls, row["pdf_url"], file_name
        )
    except (ValueError, BotoCoreError, ClientError) as error:
        raise HTTPException(502, "Unable to prepare the chapter PDF for viewing.") from error
    return row


@app.post("/learning-path/generate")
async def generate_learning_path(profile: LearningProfileInput):
    """Return an AI learning path without saving it."""
    classification, path = await build_learning_profile_payload(profile)

    return {
        "student_id": profile.student_id,
        "chapter_id": profile.chapter_id,
        "classification": classification,
        "learning_path": path,
    }


@app.post("/student-learning-profile")
async def save_student_learning_profile(profile: LearningProfileInput):
    """Save the latest learning profile for a student/chapter pair."""
    classification, path = await build_learning_profile_payload(profile)

    query = """
        INSERT INTO sgs_student_learning_profiles (
            student_id,
            chapter_id,
            chapter_title,
            reading_time_minutes,
            quiz_score,
            retry_count,
            comprehension_score,
            reader_classification,
            generated_path
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (student_id, chapter_id)
        DO UPDATE SET
            chapter_title = EXCLUDED.chapter_title,
            reading_time_minutes = EXCLUDED.reading_time_minutes,
            quiz_score = EXCLUDED.quiz_score,
            retry_count = EXCLUDED.retry_count,
            comprehension_score = EXCLUDED.comprehension_score,
            reader_classification = EXCLUDED.reader_classification,
            generated_path = EXCLUDED.generated_path,
            updated_at = NOW()
        RETURNING *;
    """

    try:
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    query,
                    (
                        profile.student_id,
                        profile.chapter_id,
                        profile.chapter_title,
                        profile.reading_time_minutes,
                        profile.quiz_score,
                        profile.retry_count,
                        profile.comprehension_score,
                        classification,
                        Jsonb(path),
                    ),
                )
                saved_profile = await cursor.fetchone()
                await connection.commit()
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(
            status_code=500,
            detail="Learning profile table is missing. Run backend/migrations/001_ai_learning_path.sql manually.",
        ) from error
    except psycopg.Error as error:
        raise HTTPException(
            status_code=500,
            detail="Unable to save student learning profile.",
        ) from error

    return {
        "profile": saved_profile,
        "learning_path": path,
    }


@app.get("/student-learning-profile")
async def get_student_learning_profile(
    student_id: int = Query(..., ge=1),
    chapter_id: int = Query(..., ge=1),
):
    enforce_student_id(student_id)
    query = """
        SELECT *
        FROM sgs_student_learning_profiles
        WHERE student_id = %s AND chapter_id = %s
        LIMIT 1;
    """

    try:
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(query, (student_id, chapter_id))
                profile = await cursor.fetchone()
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(
            status_code=500,
            detail="Learning profile table is missing. Run backend/migrations/001_ai_learning_path.sql manually.",
        ) from error
    except psycopg.Error as error:
        raise HTTPException(
            status_code=500,
            detail="Unable to fetch student learning profile.",
        ) from error

    if profile is None:
        raise HTTPException(status_code=404, detail="No learning profile found for this student and chapter.")

    return {"profile": profile}
