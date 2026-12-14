from typing import Literal
from uuid import UUID, uuid4
import os
import json
import base64
import logging
import mimetypes
import unicodedata
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

import psycopg
import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import PoolTimeout
from starlette.concurrency import run_in_threadpool
from saraswati_tenant import SchoolMiddleware, current_school, s3_path_validator

from database import initialize_database_pool, close_database_pool, database_connection

from ai_learning_path_service import classify_performance, classify_reader, get_learning_path_generator
from mock_attempt import create_attempt, read_attempt
from student_analysis import create_student_analysis_router
from student_timetable import create_student_timetable_router
from notification_order import newest_notifications
from student_access import require_student_identifiers
from subject_learning_path import create_subject_learning_path_router
from student_selection import StudentSelectionMiddleware, require_selected_student, selected_student_id, student_selection_enabled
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


# The last registered middleware is outermost. CORS wraps tenant errors/preflight;
# only the shared kit resolves the request host for actual API requests.
app.add_middleware(StudentSelectionMiddleware)
app.add_middleware(SchoolMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=get_cors_origins(),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT"],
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


class PerformanceLearningPathInput(BaseModel):
    student_id: int = Field(..., ge=1)
    assignment_marks: float = Field(..., ge=0, le=100)
    quiz_score: float = Field(..., ge=0, le=100)
    unit_test_marks: float = Field(..., ge=0, le=100)
    retry_count: int = Field(..., ge=0, le=500)


class StudyContentGenerationInput(BaseModel):
    student_id: int = Field(..., ge=1)
    chapter_content_id: int = Field(..., ge=1)
    classification: str | None = Field(default=None, max_length=40)


class QuizGenerationInput(BaseModel):
    chapter_id: int = Field(..., ge=1)
    question_count: int = Field(default=5, ge=3, le=10)
    user_email: str = Field(..., min_length=3, max_length=150)


class MockTestGenerationInput(BaseModel):
    chapter_id: int = Field(..., ge=1)
    user_email: str = Field(..., min_length=3, max_length=150)


class SavedQuizSubmission(BaseModel):
    attempt_id: UUID
    answers: list[int] = Field(min_length=1, max_length=10)


class SavedPracticeProgress(BaseModel):
    answers: list[int | None] = Field(max_length=10)
    remaining_seconds: int | None = Field(default=None, ge=1, le=900)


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
    email: str = Field(..., min_length=3, max_length=150)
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

    object_key = parsed.path.lstrip("/")
    s3_path_validator(object_key, current_school().tenant_id)
    return parsed.netloc, object_key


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
    selected_id = selected_student_id()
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
    parameters = (student_email, student_email, student_email) if student_email else ()
    if selected_id is not None:
        identity_filter = "AND student.student_id = %s AND COALESCE(student.is_active, true)"
        parameters = (selected_id,)
    query = f"""
        SELECT
            student.student_id,
            student.full_name,
            class_master.academic_year,
            student.roll_no,
            student.admission_no,
            student.class_id,
            COALESCE(NULLIF(BTRIM(class_master.class_name), ''), NULLIF(BTRIM(student.class_name), ''), student.class_id::text) AS class_name,
            COALESCE(NULLIF(BTRIM(student.section), ''), class_master.section_name) AS section,
            student.student_email,
            student.student_phone
        FROM student_master student
        LEFT JOIN class_master class_master
          ON class_master.tenant_id = student.tenant_id AND class_master.class_id = student.class_id
        WHERE COALESCE(student.record_status, 'Active') = 'Active'
          {identity_filter}
        ORDER BY
            CASE WHEN student.admission_no IS NULL THEN 1 ELSE 0 END,
            student.student_id DESC
        LIMIT 1;
    """

    async with get_connection() as connection:
        async with connection.cursor(row_factory=dict_row) as cursor:
            await cursor.execute(query, parameters)
            student = await cursor.fetchone()

    if student is None:
        detail = "No active student found for the logged-in email or phone number." if student_email else "No active student found."
        raise HTTPException(status_code=404, detail=detail)

    require_student_identifiers(student, str(current_school().tenant_id))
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
                    FROM student_master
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


app.include_router(create_subject_learning_path_router(
    get_connection, fetch_current_student_record, get_learning_path_generator
))
app.include_router(create_student_analysis_router(get_connection, fetch_current_student_record))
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


@app.get("/public/tenant-config")
def public_tenant_config():
    return {**current_school().public_config(), "subject_learning_path": student_selection_enabled()}


@app.get("/competitive-exams")
async def list_competitive_exams(email: str = Query(min_length=3, max_length=150)):
    await fetch_student_with_class(email)
    async with get_connection() as connection:
        async with connection.cursor(row_factory=dict_row) as cursor:
            await cursor.execute(
                """SELECT DISTINCT ON (code) code, label, target, question_count, marks_each, minutes
                   FROM exam_pattern
                   WHERE is_active IS TRUE AND COALESCE(record_status,'Active')='Active'
                   ORDER BY code, display_seq NULLS LAST, pattern_id"""
            )
            return {"items": await cursor.fetchall()}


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


@app.get("/students/current")
async def get_current_student(
    email: str | None = Query(default=None, min_length=3, max_length=150),
    selected: bool = False,
):
    try:
        if selected and selected_student_id() is None:
            raise HTTPException(status_code=401, detail="No student has been selected.")
        student = await fetch_current_student_record(email)
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(
            status_code=500,
            detail="Student master table is missing. Create student_master in PostgreSQL.",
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
                        a.due_date,
                        a.class_id,
                        a.subject_id,
                        r.assignment_result_id,
                        r.status AS submission_status,
                        grading.marks_obtained,
                        grading.total_marks,
                        CASE WHEN grading.total_marks > 0
                             THEN ROUND(grading.marks_obtained * 100 / grading.total_marks, 2)
                             ELSE NULL END AS percentage,
                        r.submitted_at,
                        r.submitted_file_name,
                        r.submitted_file_size
                    FROM assignment_master a
                    LEFT JOIN LATERAL (
                        SELECT result.* FROM assignment_results result
                        WHERE result.assignment_id = a.assignment_id
                          AND result.student_id = %s
                          AND LOWER(COALESCE(result.record_status, 'Active')) = 'active'
                        ORDER BY result.submitted_at DESC NULLS LAST, result.assignment_result_id DESC
                        LIMIT 1
                    ) r ON true
                    LEFT JOIN LATERAL (
                        SELECT NULLIF(to_jsonb(r)->>'marks_obtained', '')::numeric AS marks_obtained,
                               NULLIF(to_jsonb(r)->>'total_marks', '')::numeric AS total_marks
                    ) grading ON true
                    WHERE a.class_id = %s
                      AND LOWER(COALESCE(a.record_status, 'Active')) = 'active'
                      AND (r.assignment_result_id IS NOT NULL OR NOT EXISTS (
                          SELECT 1 FROM assignment_results target
                          WHERE target.assignment_id = a.assignment_id
                      ))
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
                        FROM file_storage_metadata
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
            detail="Assignment tables are missing. Confirm assignment_master and assignment_results exist.",
        ) from error
    except psycopg.Error as error:
        logger.exception("Unable to fetch assignments from PostgreSQL.")
        raise HTTPException(status_code=500, detail="Unable to fetch assignments.") from error

    attachments_by_assignment: dict[int, list[dict]] = {}
    for attachment in attachment_rows:
        try:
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
            # Never sign a cross-tenant or malformed object key. A bad legacy
            # attachment must not prevent the student's other assignments from
            # loading, so omit only that attachment and retain the assignment.
            logger.warning(
                "Skipping invalid assignment attachment %s for assignment %s: %s",
                attachment.get("file_id"),
                attachment.get("assignment_id"),
                error,
            )
        except (BotoCoreError, ClientError) as error:
            raise HTTPException(status_code=502, detail="Unable to create assignment attachment links.") from error

    normalized_assignments = []
    for index, assignment in enumerate(assignments, start=1):
        submitted = bool(assignment.get("submitted_at") or assignment.get("submitted_file_name"))
        normalized_assignments.append(
            {
                "number": index,
                "assignment_id": assignment["assignment_id"],
                "assignment_title": assignment.get("assignment_title") or "Assignment",
                "assignment_text": assignment.get("assignment_text") or "",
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

    if not file_bytes.startswith(b"%PDF-"):
        raise HTTPException(415, "Choose a valid PDF file.")
    if len(file_bytes) != payload.file_size:
        raise HTTPException(status_code=400, detail="Uploaded file size does not match file metadata.")

    uploaded_object = None
    committed = False
    try:
        student = await fetch_current_student_record(payload.student_email)
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT a.assignment_id, a.assignment_title, a.due_date, a.subject_id
                    FROM assignment_master a
                    WHERE a.assignment_id = %s
                      AND a.class_id = %s
                      AND LOWER(COALESCE(a.record_status, 'Active')) = 'active'
                      AND (EXISTS (
                          SELECT 1 FROM assignment_results target
                          WHERE target.assignment_id = a.assignment_id AND target.student_id = %s
                            AND LOWER(COALESCE(target.record_status, 'Active')) = 'active'
                      ) OR NOT EXISTS (
                          SELECT 1 FROM assignment_results target
                          WHERE target.assignment_id = a.assignment_id
                      ))
                    LIMIT 1 FOR UPDATE;
                    """,
                    (payload.assignment_id, student["class_id"], student["student_id"]),
                )
                assignment = await cursor.fetchone()
                if assignment is None:
                    raise HTTPException(status_code=404, detail="Assignment not found.")

                await cursor.execute(
                    """
                    SELECT assignment_result_id
                    FROM assignment_results
                    WHERE assignment_id = %s
                      AND student_id = %s
                      AND LOWER(COALESCE(record_status, 'Active')) = 'active'
                    ORDER BY submitted_at DESC NULLS LAST, assignment_result_id DESC
                    LIMIT 1;
                    """,
                    (payload.assignment_id, student["student_id"]),
                )
                existing_result = await cursor.fetchone()

                bucket = (os.getenv("AWS_S3_BUCKET_NAME") or "").strip()
                if not bucket:
                    raise HTTPException(503, "Assignment PDF storage is not configured.")
                object_key = (
                    f"{current_school().tenant_id}/submissions/{assignment['assignment_id']}/"
                    f"{student['student_id']}/{uuid4().hex}.pdf"
                )
                s3_path_validator(object_key, current_school().tenant_id)
                s3 = get_s3_client()
                try:
                    await run_in_threadpool(s3.put_object, Bucket=bucket, Key=object_key,
                                            Body=file_bytes, ContentType="application/pdf")
                except (BotoCoreError, ClientError) as error:
                    raise HTTPException(502, "Unable to upload the assignment PDF.") from error
                uploaded_object = (s3, bucket, object_key)
                s3_url = f"s3://{bucket}/{object_key}"

                if existing_result:
                    await cursor.execute(
                        """
                        UPDATE assignment_results
                        SET status = 'Submitted',
                            submitted_at = CURRENT_TIMESTAMP,
                            submitted_file_name = %s,
                            submitted_file_type = %s,
                            submitted_file_size = %s,
                            submitted_file_s3_url = %s,
                            submitted_file_content = NULL
                        WHERE assignment_result_id = %s
                        RETURNING assignment_result_id, submitted_at, submitted_file_name, submitted_file_size;
                        """,
                        (
                            payload.file_name,
                            payload.file_type or "application/octet-stream",
                            payload.file_size,
                            s3_url,
                            existing_result["assignment_result_id"],
                        ),
                    )
                else:
                    await cursor.execute(
                        """
                        INSERT INTO assignment_results (
                            tenant_id, assignment_id,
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
                        VALUES (platform.current_tenant_id(), %s, %s, %s, %s, %s, 'Submitted', %s, CURRENT_TIMESTAMP, %s, %s, %s, %s, %s)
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
                            payload.file_type or "application/octet-stream",
                            payload.file_size,
                            s3_url,
                            str(student["student_id"]),
                        ),
                    )

                saved_submission = await cursor.fetchone()
            await connection.commit()
            committed = True
    except HTTPException:
        raise
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(
            status_code=500,
            detail="Assignment tables are missing. Confirm assignment_master and assignment_results exist.",
        ) from error
    except psycopg.Error as error:
        raise HTTPException(status_code=500, detail="Unable to save assignment submission.") from error

    finally:
        if uploaded_object and not committed:
            s3, bucket, object_key = uploaded_object
            try:
                await run_in_threadpool(s3.delete_object, Bucket=bucket, Key=object_key)
            except (BotoCoreError, ClientError):
                logger.exception("Unable to clean up failed assignment upload.")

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
        FROM class_master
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
            detail="Class master table is missing. Confirm class_master exists.",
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
        FROM subject_master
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
            detail="Subject master table is missing. Confirm subject_master exists.",
        ) from error
    except psycopg.Error as error:
        raise HTTPException(status_code=500, detail="Unable to fetch subjects.") from error

    return {"subjects": subjects}


@app.get("/chapter-content-list")
async def get_chapter_content_list(
    class_id: int = Query(..., ge=1),
    subject_id: int = Query(..., ge=1),
    email: str = Query(..., min_length=3, max_length=150),
):
    student = await fetch_student_with_class(email)
    if class_id != student["class_id"]:
        raise HTTPException(status_code=403, detail="This class is not assigned to the logged-in student.")
    query = """
        SELECT c.chapter_id AS chapter_content_id, c.chapter_name AS content_title
        FROM chapter_master c JOIN subject_master s
          ON s.tenant_id=c.tenant_id AND s.subject_id=c.subject_id
        WHERE s.class_id=%s AND s.subject_id=%s
          AND COALESCE(c.record_status,'Active')='Active'
          AND EXISTS (
              SELECT 1 FROM file_storage_metadata f
              WHERE f.tenant_id=c.tenant_id AND f.entity_id=c.chapter_id
                AND UPPER(BTRIM(f.entity_type))=%s AND f.is_textbook IS TRUE
                AND COALESCE(f.record_status,'Active')='Active'
                AND LOWER(f.file_name) LIKE '%%.pdf'
                AND NULLIF(BTRIM(f.file_url),'') IS NOT NULL
          )
        ORDER BY c.chapter_order NULLS LAST,c.chapter_no NULLS LAST,c.chapter_id
    """

    try:
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(query, (class_id, subject_id, STUDY_MATERIAL_ENTITY_TYPE))
                chapters = await cursor.fetchall()
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(
            status_code=500,
            detail="Chapter content table is missing. Confirm chapter_content exists.",
        ) from error
    except psycopg.Error as error:
        raise HTTPException(status_code=500, detail="Unable to fetch chapters.") from error

    return {"chapters": chapters}


@app.get("/study-material-options")
async def get_study_material_options(
    subject_id: int = Query(..., ge=1),
    email: str = Query(..., min_length=3, max_length=150),
):
    student = await fetch_student_with_class(email)
    query = """
        SELECT metadata.file_id, metadata.file_name AS content_title,
               metadata.file_name, metadata.created_at,
               chapter.chapter_id, chapter.chapter_name
        FROM file_storage_metadata metadata
        JOIN chapter_master chapter ON chapter.chapter_id = metadata.entity_id
        JOIN subject_master subject ON subject.subject_id = chapter.subject_id
        WHERE UPPER(BTRIM(metadata.entity_type)) = %s
          AND subject.subject_id = %s AND subject.class_id = %s
          AND metadata.is_textbook IS FALSE
          AND LOWER(COALESCE(metadata.record_status, 'Active')) = 'active'
        ORDER BY metadata.created_at DESC NULLS LAST, metadata.file_id DESC
    """
    try:
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(query, (STUDY_MATERIAL_ENTITY_TYPE, subject_id, student['class_id']))
                rows = await cursor.fetchall()
    except psycopg.Error as error:
        raise HTTPException(status_code=500, detail="Unable to fetch study materials.") from error
    return {"materials": rows}


@app.get("/study-materials")
async def get_study_materials(
    chapter_content_id: int | None = Query(default=None, ge=1),
    email: str = Query(..., min_length=3, max_length=150),
    file_id: int | None = Query(default=None, ge=1),
    subject_id: int | None = Query(default=None, ge=1),
    chapter_id: int | None = Query(default=None, ge=1),
):
    if subject_id is None:
        raise HTTPException(422, "Select a subject.")
    student = await fetch_student_with_class(email)
    query = """
        SELECT f.file_id, f.file_name, f.file_url, f.created_at,
               c.chapter_id, c.chapter_name, f.file_name AS content_title
        FROM file_storage_metadata f
        JOIN chapter_master c ON c.tenant_id=f.tenant_id AND c.chapter_id=f.entity_id
        JOIN subject_master s ON s.tenant_id=c.tenant_id AND s.subject_id=c.subject_id
        WHERE UPPER(BTRIM(f.entity_type))=%s AND f.is_textbook IS FALSE
          AND s.subject_id=%s AND s.class_id=%s
          AND (%s::bigint IS NULL OR f.file_id=%s)
          AND (%s::bigint IS NULL OR c.chapter_id=%s)
          AND LOWER(COALESCE(f.record_status,'Active'))='active'
        ORDER BY f.created_at DESC NULLS LAST, f.file_id DESC
    """
    chapter_id = chapter_id or chapter_content_id
    params = (STUDY_MATERIAL_ENTITY_TYPE, subject_id, student["class_id"],
              file_id, file_id, chapter_id, chapter_id)

    try:
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    query,
                    params,
                )
                rows = await cursor.fetchall()
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(
            status_code=500,
            detail="File metadata table is missing. Confirm file_storage_metadata exists.",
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
            materials.append(
                {
                    "file_id": row["file_id"],
                    "chapter_id": row["chapter_id"],
                    "chapter_name": row["chapter_name"],
                    "content_title": row["content_title"],
                    "file_name": row["file_name"],
                    "content_type": (Path(row["file_name"]).suffix.lstrip('.').upper() or "FILE"),
                    "view_url": view_url,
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
    query = """
        SELECT c.chapter_id, c.chapter_name AS content_title
        FROM chapter_master c JOIN subject_master s
          ON s.tenant_id=c.tenant_id AND s.subject_id=c.subject_id
        WHERE s.class_id=%s AND (%s::bigint IS NULL OR s.subject_id=%s)
          AND COALESCE(c.record_status,'Active')='Active'
          AND EXISTS (
            SELECT 1 FROM file_storage_metadata f
            WHERE f.tenant_id=c.tenant_id AND f.entity_id=c.chapter_id
              AND UPPER(BTRIM(f.entity_type))='CHAPTER_STUDY_MATERIAL'
              AND COALESCE(f.record_status,'Active')='Active'
              AND LOWER(f.file_name) LIKE '%%.pdf'
              AND NULLIF(BTRIM(f.file_url),'') IS NOT NULL
          )
        ORDER BY c.chapter_order NULLS LAST,c.chapter_no NULLS LAST,c.chapter_id
    """

    try:
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(query, (student["class_id"], subject_id, subject_id))
                chapters = await cursor.fetchall()
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(
            status_code=500,
            detail="Chapter tables are missing. Confirm chapter master and content tables exist.",
        ) from error
    except psycopg.Error as error:
        raise HTTPException(status_code=500, detail="Unable to fetch quiz chapters.") from error

    return {"chapters": chapters}


@app.get("/notices")
async def get_notices(
    student_class: str | None = Query(default=None, min_length=1),
):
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
        FROM notice_board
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
            detail="Notice board table is missing. Confirm notice_board exists.",
        ) from error
    except psycopg.Error as error:
        raise HTTPException(status_code=500, detail="Unable to fetch notices.") from error

    return {"notices": notices}


@app.get("/notifications")
async def get_notifications(email: str = Query(..., min_length=3, max_length=150)):
    student_query = """
        SELECT
            student.student_id,
            student.class_id,
            student.student_email,
            COALESCE(NULLIF(BTRIM(class_master.class_name), ''), NULLIF(BTRIM(student.class_name), ''), student.class_id::text) AS class_name
        FROM student_master student
        LEFT JOIN class_master class_master
          ON class_master.class_id = student.class_id
        WHERE COALESCE(student.record_status, 'Active') = 'Active'
          AND LOWER(BTRIM(student.student_email)) = LOWER(BTRIM(%s))
        ORDER BY
            CASE WHEN student.admission_no IS NULL THEN 1 ELSE 0 END,
            student.student_id DESC
        LIMIT 1;
    """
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
        FROM assignment_master a
        LEFT JOIN subject_master s ON s.subject_id = a.subject_id
        LEFT JOIN chapter_master c ON c.chapter_id = a.chapter_id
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
        FROM notice_board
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
        FROM assessment_results result
        INNER JOIN assessments assessment
          ON assessment.assessment_id = result.assessment_id
        WHERE result.student_id = %s
          AND COALESCE(result.record_status, 'Active') = 'Active'
          AND COALESCE(assessment.record_status, 'Active') = 'Active'
        ORDER BY result.created_at DESC NULLS LAST, assessment.assessment_id DESC
        LIMIT 10;
    """
    read_status_query = """
        SELECT notification_type, source_id
        FROM student_notification_status
        WHERE student_id = %s
          AND read_at IS NOT NULL;
    """

    scoped_student = await fetch_current_student_record(email) if selected_student_id() is not None else None
    try:
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                student = scoped_student
                if student is None:
                    await cursor.execute(student_query, (email,))
                    student = await cursor.fetchone()
                    if student is None:
                        raise HTTPException(status_code=404, detail="No active student found.")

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
async def mark_notifications_read(payload: NotificationReadInput):
    student = await fetch_current_student_record(payload.email)
    parsed_notifications = []
    for notification_id in payload.notification_ids:
        notification_type, separator, source_id = notification_id.partition("-")
        if separator and notification_type in {"notice", "assignment", "result"} and source_id.isdigit():
            parsed_notifications.append((notification_type, int(source_id)))

    if not parsed_notifications:
        return {"marked_read": 0}

    query = """
        INSERT INTO student_notification_status (
            tenant_id, student_id,
            notification_type,
            source_id,
            first_seen_at,
            read_at
        )
        VALUES (platform.current_tenant_id(), %s, %s, %s, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        ON CONFLICT (tenant_id, student_id, notification_type, source_id)
        DO UPDATE SET read_at = CURRENT_TIMESTAMP;
    """
    try:
        async with get_connection() as connection:
            async with connection.cursor() as cursor:
                await cursor.executemany(
                    query,
                    [(student["student_id"], notification_type, source_id) for notification_type, source_id in parsed_notifications],
                )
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
        FROM help_support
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
            detail="Help and support table is missing. Confirm help_support exists.",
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
        SELECT c.chapter_id, c.chapter_name AS chapter_title, c.subject_id, s.subject_name, '' AS full_text_content
        FROM chapter_master c JOIN subject_master s
          ON s.tenant_id=c.tenant_id AND s.subject_id=c.subject_id
        WHERE c.chapter_id=%s AND s.class_id=%s
          AND COALESCE(c.record_status,'Active')='Active'
    """

    try:
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(query, (chapter_id, class_id))
                chapter = await cursor.fetchone()
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(
            status_code=500,
            detail="Chapter content table is missing. Create chapter_content in PostgreSQL.",
        ) from error
    except psycopg.Error as error:
        raise HTTPException(status_code=500, detail="Unable to fetch chapter content.") from error

    if chapter is None:
        raise HTTPException(status_code=404, detail="Chapter content not found.")

    return chapter


async def fetch_quiz_study_material_parts(chapter_id: int) -> tuple[list[dict], list[str]]:
    """Load a bounded set of chapter PDFs for Gemini's native document input."""
    query = """
        SELECT file_name, file_url
        FROM file_storage_metadata
        WHERE entity_id = %s
          AND UPPER(BTRIM(entity_type)) = %s
          AND LOWER(COALESCE(record_status, 'Active')) = 'active'
          AND LOWER(file_name) LIKE '%%.pdf'
        ORDER BY created_at DESC NULLS LAST, file_id DESC
        LIMIT 3;
    """

    try:
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(query, (chapter_id, STUDY_MATERIAL_ENTITY_TYPE))
                rows = await cursor.fetchall()
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(
            status_code=500,
            detail="File metadata table is missing. Confirm file_storage_metadata exists.",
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


async def verified_practice_identity():
    if selected_student_id() is None:
        raise HTTPException(401, "Sign in and select a student to continue.")
    student = await fetch_current_student_record()
    return student["student_email"] or student["student_phone"]


def practice_questions(questions):
    return [{"question": item["question"], "options": item["options"]} for item in questions]


async def create_practice_test(student, chapter, test_type, questions, duration):
    async with get_connection() as connection:
        async with connection.cursor() as cursor:
            await cursor.execute(
                """INSERT INTO student_saved_tests
                   (tenant_id, student_id, chapter_id, subject_id, chapter_title, test_type, questions, duration_minutes)
                   VALUES (platform.current_tenant_id(), %s, %s, %s, %s, %s, %s, %s) RETURNING test_id""",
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
                   FROM student_saved_tests WHERE test_id = %s AND student_id = %s AND test_type = %s""",
                (test_id, student_id, test_type),
            )
            test = await cursor.fetchone()
    if test is None:
        raise HTTPException(404, "Test not found.")
    return test


@app.get("/practice-attempt-history/{test_type}")
async def list_practice_attempt_history(test_type: Literal["quiz", "mock"]):
    student = await fetch_current_student_record(await verified_practice_identity())
    if test_type == "quiz":
        query = """
            SELECT r.response_id AS attempt_id, r.chapter_id, c.chapter_name,
                   COALESCE(s.subject_name, 'Unknown subject') AS subject_name,
                   r.completed_at AS attempted_at, r.score, r.total_marks
            FROM quiz_response r
            LEFT JOIN chapter_master c ON c.chapter_id = r.chapter_id
            LEFT JOIN subject_master s ON s.subject_id = COALESCE(r.subject_id, c.subject_id)
            WHERE r.student_id = %s AND r.completed_flag
              AND LOWER(COALESCE(r.record_status, 'Active')) = 'active'
            ORDER BY r.completed_at DESC NULLS LAST, r.response_id DESC
        """
    else:
        query = """
            SELECT r.result_id AS attempt_id, a.chapter_id, c.chapter_name,
                   COALESCE(NULLIF(BTRIM(a.subject), ''), s.subject_name, 'Unknown subject') AS subject_name,
                   a.assessment_date AS attempted_at, r.marks_obtained AS score, a.max_marks AS total_marks
            FROM assessment_results r
            JOIN assessments a USING (assessment_id)
            LEFT JOIN chapter_master c ON c.chapter_id = a.chapter_id
            LEFT JOIN subject_master s ON s.subject_id = c.subject_id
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
async def list_saved_practice(test_type: Literal["quiz", "mock"]):
    student = await fetch_student_with_class(await verified_practice_identity())
    async with get_connection() as connection:
        async with connection.cursor(row_factory=dict_row) as cursor:
            await cursor.execute(
                """WITH attempts AS (
                      SELECT saved_test_id AS test_id, score, total_marks, completed_at AS date
                      FROM quiz_response
                      WHERE student_id = %s AND completed_flag AND record_status = 'Active'
                        AND saved_test_id IS NOT NULL
                      UNION ALL
                      SELECT a.saved_test_id, r.marks_obtained, a.max_marks, a.assessment_date
                      FROM assessments a JOIN assessment_results r USING (assessment_id)
                      WHERE r.student_id = %s AND r.record_status = 'Active'
                        AND a.record_status = 'Active' AND a.saved_test_id IS NOT NULL
                   )
                   SELECT t.test_id, t.chapter_title, s.subject_name, t.duration_minutes, t.saved_at,
                          COALESCE((SELECT jsonb_agg(jsonb_build_object(
                              'score', a.score, 'total_marks', a.total_marks, 'date', a.date
                          ) ORDER BY a.date DESC) FROM attempts a WHERE a.test_id = t.test_id),
                          '[]'::jsonb) AS attempts
                   FROM student_saved_tests t
                   LEFT JOIN subject_master s ON s.subject_id = t.subject_id
                   WHERE t.student_id = %s AND t.test_type = %s AND t.saved_at IS NOT NULL
                   ORDER BY t.saved_at DESC, t.test_id DESC""",
                (student["student_id"], student["student_id"], student["student_id"], test_type),
            )
            return {"items": await cursor.fetchall()}


@app.put("/saved-practice/{test_type}/{test_id}")
async def save_practice(
    test_type: Literal["quiz", "mock"], test_id: int,
    payload: SavedPracticeProgress | None = None,
):
    student = await fetch_student_with_class(await verified_practice_identity())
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
                """UPDATE student_saved_tests SET saved_at = CURRENT_TIMESTAMP,
                       saved_progress = COALESCE(%s, saved_progress)
                   WHERE test_id = %s AND student_id = %s AND test_type = %s""",
                (progress, test_id, student["student_id"], test_type),
            )
            if not cursor.rowcount:
                raise HTTPException(404, "Test not found.")
        await connection.commit()
    return {"saved": True}


@app.get("/saved-practice/{test_type}/{test_id}")
async def open_practice(test_type: Literal["quiz", "mock"], test_id: int):
    student = await fetch_student_with_class(await verified_practice_identity())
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
async def submit_practice_quiz(test_id: int, payload: SavedQuizSubmission):
    identity = await verified_practice_identity()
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
async def generate_ai_quiz(payload: QuizGenerationInput):
    student = await fetch_student_with_class(await verified_practice_identity())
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
    await verified_practice_identity()
    raise HTTPException(410, "Submit answers through the saved practice endpoint.")


async def persist_quiz_result(payload: QuizResultInput, saved_test_id: int | None = None, attempt_id: UUID | None = None):
    try:
        student = await fetch_current_student_record(payload.student_email)

        chapter = await fetch_chapter_for_quiz(payload.chapter_id, student["class_id"])

        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT COALESCE(MAX(attempt_count), 0) + 1 AS next_attempt
                    FROM quiz_response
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
                    INSERT INTO quiz_response (
                        tenant_id, student_id,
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
                    VALUES (platform.current_tenant_id(), %s, %s, true, %s, 'Active', 1, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
                    ON CONFLICT (tenant_id, student_id, saved_practice_attempt_id) DO NOTHING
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
                           FROM quiz_response WHERE student_id = %s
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
        FROM quiz_response response
        LEFT JOIN chapter_master chapter ON chapter.chapter_id = response.chapter_id
        LEFT JOIN subject_master subject ON subject.subject_id = response.subject_id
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
async def generate_ai_mock_test(payload: MockTestGenerationInput):
    question_count = 5
    identity = await verified_practice_identity()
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
async def save_mock_test_result(payload: MockTestResultInput):
    identity = await verified_practice_identity()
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
                    """INSERT INTO assessments
                         (tenant_id, mock_attempt_id, saved_test_id, title, chapter_id, assessment_date, max_marks,
                          class_name, section, class_id, subject, total_students, submitted)
                       VALUES (platform.current_tenant_id(), %s, %s, %s, %s, (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Kolkata')::date,
                               5, %s, %s, %s, %s, 1, 1)
                       ON CONFLICT (tenant_id, mock_attempt_id) DO NOTHING RETURNING assessment_id""",
                    (attempt["attempt"], test_id, f"Mock Test - {subject}", chapter["chapter_id"],
                     student["class_name"], student["section"] or "", student["class_id"], subject),
                )
                assessment = await cursor.fetchone()
                if assessment:
                    await cursor.execute(
                        """INSERT INTO assessment_results
                             (tenant_id, assessment_id, student_id, roll_number, student_name, marks_obtained, percentage)
                           VALUES (platform.current_tenant_id(), %s, %s, %s, %s, %s, %s)""",
                        (assessment["assessment_id"], student["student_id"], student["roll_no"] or "",
                         student["full_name"], score, percentage),
                    )
                await cursor.execute(
                    """SELECT r.result_id, r.marks_obtained AS score, a.max_marks AS total_marks, r.percentage
                       FROM assessments a JOIN assessment_results r USING (assessment_id)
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


def normalize_percent(value) -> float:
    if value is None:
        return 0.0

    numeric_value = float(value)
    # Canonical kit assessment/quiz values are percentages, including 0-20.
    return round(max(0, min(numeric_value, 100)), 2)


async def calculate_performance_summary(student_id: int) -> dict:
    query = """
        SELECT
            (
                SELECT AVG(COALESCE(result.percentage,
                    result.marks_obtained / NULLIF(assessment.max_marks, 0) * 100))
                FROM assessment_results result
                JOIN assessments assessment ON assessment.assessment_id = result.assessment_id
                WHERE result.student_id = %(student_id)s
                  AND assessment.assessment_type = 'assignment'
                  AND COALESCE(result.record_status, 'Active') = 'Active'
                  AND COALESCE(assessment.record_status, 'Active') = 'Active'
                  AND COALESCE(result.is_absent, false) = false
            ) AS assignment_marks,
            (
                SELECT AVG(COALESCE(percentage, score))
                FROM quiz_response
                WHERE student_id = %(student_id)s
                  AND COALESCE(completed_flag, true) = true
            ) AS quiz_score,
            (
                SELECT GREATEST(COUNT(*) - 1, 0)
                FROM quiz_response
                WHERE student_id = %(student_id)s
                  AND COALESCE(completed_flag, true) = true
            ) AS retry_count,
            (
                SELECT AVG(COALESCE(
                    result.percentage,
                    (result.marks_obtained / NULLIF(assessment.max_marks, 0)) * 100
                ))
                FROM assessment_results result
                INNER JOIN assessments assessment
                  ON assessment.assessment_id = result.assessment_id
                WHERE result.student_id = %(student_id)s
                  AND COALESCE(result.record_status, 'Active') = 'Active'
                  AND COALESCE(assessment.record_status, 'Active') = 'Active'
                  AND COALESCE(result.is_absent, false) = false
                  AND assessment.assessment_type IN ('test', 'exam')
            ) AS unit_test_marks;
    """

    try:
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(query, {"student_id": student_id})
                row = await cursor.fetchone() or {}
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(
            status_code=500,
            detail="Performance tables are missing. Confirm assignment, quiz, assessment, and assessment result tables exist.",
        ) from error
    except psycopg.Error as error:
        raise HTTPException(status_code=500, detail="Unable to fetch performance summary.") from error

    metrics = {
        "assignment_marks": normalize_percent(row.get("assignment_marks")),
        "quiz_score": normalize_percent(row.get("quiz_score")),
        "unit_test_marks": normalize_percent(row.get("unit_test_marks")),
        "retry_count": int(row.get("retry_count") or 0),
    }
    classification = classify_performance(**metrics)

    return {
        "student_id": student_id,
        **metrics,
        "classification": classification,
    }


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
        FROM assessment_results result
        INNER JOIN assessments assessment
          ON assessment.assessment_id = result.assessment_id
        LEFT JOIN exam_master exam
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
            "exam_type": row.get("exam_name") or row.get("assessment_type") or row.get("title"),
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
    student_id: int = Query(..., ge=1),
):
    require_selected_student(student_id)
    return await calculate_performance_summary(student_id)


@app.post("/learning-path/generate-overall")
async def generate_overall_learning_path(payload: PerformanceLearningPathInput):
    require_selected_student(payload.student_id)
    metrics = {
        "assignment_marks": round(payload.assignment_marks, 2),
        "quiz_score": round(payload.quiz_score, 2),
        "unit_test_marks": round(payload.unit_test_marks, 2),
        "retry_count": payload.retry_count,
    }
    classification = classify_performance(**metrics)

    try:
        path = await get_learning_path_generator().generate_path(
            "Overall Performance",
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
    }


@app.post("/ai/generate-study-content")
async def generate_study_content(payload: StudyContentGenerationInput):
    require_selected_student(payload.student_id)
    performance = await calculate_performance_summary(payload.student_id)
    classification = payload.classification or performance["classification"]

    query = """
        SELECT
            chapter_content_id,
            content_title,
            full_text_content
        FROM chapter_content
        WHERE chapter_content_id = %s
          AND full_text_content IS NOT NULL
          AND BTRIM(full_text_content) <> ''
        LIMIT 1;
    """

    try:
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(query, (payload.chapter_content_id,))
                chapter = await cursor.fetchone()
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(
            status_code=500,
            detail="Chapter content table is missing. Confirm chapter_content exists.",
        ) from error
    except psycopg.Error as error:
        raise HTTPException(status_code=500, detail="Unable to fetch chapter content.") from error

    if chapter is None:
        raise HTTPException(status_code=404, detail="Chapter content not found.")

    chapter_text = str(chapter["full_text_content"])[:18000]
    prompt = f"""
        You are an expert school teacher. Generate personalized study content for a student.

        Learner type: {classification}
        Chapter title: {chapter["content_title"]}
        Overall performance metrics:
        {json.dumps({key: performance[key] for key in ["assignment_marks", "quiz_score", "unit_test_marks", "retry_count"]})}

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
        "generated_content": generated_content,
    }


@app.get("/chapter-content")
async def get_chapter_content(
    chapter_content_id: int | None = Query(default=None, ge=1),
    subject: str | None = Query(default=None, min_length=1),
    lesson: str | None = Query(default=None, min_length=1),
    email: str = Query(..., min_length=3, max_length=150),
):
    student = await fetch_student_with_class(email)
    if chapter_content_id is not None:
        query = """
            SELECT c.chapter_id AS chapter_content_id, c.chapter_id, s.class_id,
                   c.subject_id, c.chapter_name AS content_title, '' AS full_text_content,
                   'pdf' AS content_format, f.file_url AS pdf_url, f.file_name
            FROM chapter_master c
            JOIN subject_master s ON s.tenant_id=c.tenant_id AND s.subject_id=c.subject_id
            JOIN file_storage_metadata f ON f.tenant_id=c.tenant_id AND f.entity_id=c.chapter_id
            WHERE UPPER(BTRIM(f.entity_type))=%s AND c.chapter_id=%s AND s.class_id=%s
              AND f.is_textbook IS TRUE AND COALESCE(f.record_status,'Active')='Active'
              AND COALESCE(c.record_status,'Active')='Active'
              AND LOWER(f.file_name) LIKE '%%.pdf' AND NULLIF(BTRIM(f.file_url),'') IS NOT NULL
            ORDER BY f.created_at DESC NULLS LAST,f.file_id DESC
            LIMIT 1
        """

        try:
            async with get_connection() as connection:
                async with connection.cursor(row_factory=dict_row) as cursor:
                    await cursor.execute(
                        query,
                        (STUDY_MATERIAL_ENTITY_TYPE, chapter_content_id, student["class_id"]),
                    )
                    row = await cursor.fetchone()
        except psycopg.errors.UndefinedTable as error:
            raise HTTPException(
                status_code=500,
                detail="Chapter content table is missing. Create chapter_content in PostgreSQL.",
            ) from error
        except psycopg.Error as error:
            raise HTTPException(
                status_code=500,
                detail="Unable to fetch chapter content.",
            ) from error

        if row is None:
            raise HTTPException(
                status_code=404,
                detail="No chapter content found for this selection.",
            )

        pdf_url = str(row.get("pdf_url") or "").strip()
        if pdf_url:
            try:
                file_name = row.get("file_name") or f"{row.get('content_title') or 'chapter'}.pdf"
                view_url, download_url = await run_in_threadpool(create_material_urls, pdf_url, file_name)
            except (ValueError, BotoCoreError, ClientError) as error:
                raise HTTPException(
                    status_code=502,
                    detail="Unable to prepare the chapter PDF for viewing.",
                ) from error
            row["view_url"] = view_url
            row["download_url"] = download_url

        return row

    if subject is None or lesson is None:
        raise HTTPException(
            status_code=400,
            detail="Select a chapter before loading content.",
        )

    normalized_subject = subject.strip().casefold()
    normalized_lesson = lesson.strip().casefold()

    if normalized_subject != "social science":
        raise HTTPException(
            status_code=404,
            detail="No chapter content found for this subject yet.",
        )

    if normalized_lesson not in {"lesson 1", "lesson 1 +"}:
        raise HTTPException(
            status_code=404,
            detail="No chapter content found for this lesson yet.",
        )

    query = """
        SELECT full_text_content
        FROM chapter_content
        WHERE full_text_content IS NOT NULL
          AND BTRIM(full_text_content) <> ''
        LIMIT 1;
    """

    try:
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(query)
                row = await cursor.fetchone()
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(
            status_code=500,
            detail="Chapter content table is missing. Create chapter_content in PostgreSQL.",
        ) from error
    except psycopg.Error as error:
        raise HTTPException(
            status_code=500,
            detail="Unable to fetch chapter content.",
        ) from error

    if row is None:
        raise HTTPException(
            status_code=404,
            detail="No chapter content found for this selection.",
        )

    return {
        "chapter_id": 1,
        "content_title": "Lesson 1",
        "full_text_content": row["full_text_content"],
    }


@app.post("/learning-path/generate")
async def generate_learning_path(profile: LearningProfileInput):
    require_selected_student(profile.student_id)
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
    require_selected_student(profile.student_id)
    """Save the latest learning profile for a student/chapter pair."""
    classification, path = await build_learning_profile_payload(profile)

    query = """
        INSERT INTO student_learning_profiles (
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
        ON CONFLICT (tenant_id, student_id, chapter_id)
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
    require_selected_student(student_id)
    query = """
        SELECT *
        FROM student_learning_profiles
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
