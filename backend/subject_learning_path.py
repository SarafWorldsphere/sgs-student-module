from fastapi import APIRouter, HTTPException, Query
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from student_selection import selected_student_id


class SubjectPathInput(BaseModel):
    subject_id: int = Field(gt=0)


def create_subject_learning_path_router(get_connection, fetch_student, get_generator):
    router = APIRouter(prefix="/subject-learning-path")

    async def context(subject_id):
        if selected_student_id() is None:
            raise HTTPException(401, "Sign in and select a student to continue.")
        student = await fetch_student()
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """SELECT subject_id, subject_name FROM subject_master
                       WHERE subject_id=%s AND class_id=%s
                         AND COALESCE(record_status, 'Active')='Active'""",
                    (subject_id, student["class_id"]),
                )
                subject = await cursor.fetchone()
        if subject is None:
            raise HTTPException(404, "Subject is unavailable for the selected student.")
        return student, subject

    async def performance(student, subject):
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """SELECT a.assessment_id, e.exam_id,
                              COALESCE(NULLIF(BTRIM(e.exam_name), ''), NULLIF(BTRIM(a.title), ''),
                                       NULLIF(BTRIM(a.assessment_type), '')) AS name,
                              a.assessment_date, r.marks_obtained, a.max_marks
                       FROM assessment_results r
                       JOIN assessments a ON a.tenant_id=r.tenant_id AND a.assessment_id=r.assessment_id
                       LEFT JOIN exam_master e ON e.tenant_id=a.tenant_id AND e.exam_id=a.exam_id
                       WHERE r.student_id=%s AND (a.class_id=%s OR a.class_id IS NULL)
                         AND LOWER(BTRIM(a.subject))=LOWER(BTRIM(%s))
                         AND COALESCE(r.record_status, 'Active')='Active'
                         AND COALESCE(a.record_status, 'Active')='Active'
                         AND NOT COALESCE(r.is_absent, false)
                         AND r.marks_obtained IS NOT NULL AND a.max_marks > 0
                       ORDER BY a.assessment_date DESC NULLS LAST, a.assessment_id DESC""",
                    (student["student_id"], student["class_id"], subject["subject_name"]),
                )
                rows = await cursor.fetchall()
        cards = {}
        for row in rows:
            key = ("exam", row["exam_id"]) if row["exam_id"] is not None else ("assessment", row["assessment_id"])
            card = cards.setdefault(key, {"id": f"{key[0]}:{key[1]}", "name": row["name"], "marks": 0, "maximum": 0})
            card["marks"] += float(row["marks_obtained"])
            card["maximum"] += float(row["max_marks"])
        for card in cards.values():
            card["percentage"] = round(100 * card["marks"] / card["maximum"], 2)
        maximum = sum(card["maximum"] for card in cards.values())
        overall = round(100 * sum(card["marks"] for card in cards.values()) / maximum, 2) if maximum else None
        return {"overall_score": overall, "assessments": list(cards.values())}

    @router.get("")
    async def get_subject_path(subject_id: int = Query(gt=0)):
        student, subject = await context(subject_id)
        summary = await performance(student, subject)
        async with get_connection() as connection:
            row = await (await connection.execute(
                "SELECT generated_path FROM student_subject_learning_paths WHERE student_id=%s AND subject_id=%s",
                (student["student_id"], subject_id),
            )).fetchone()
        return {**summary, "saved_path": row[0] if row else None}

    @router.post("")
    async def generate_subject_path(payload: SubjectPathInput):
        student, subject = await context(payload.subject_id)
        summary = await performance(student, subject)
        score = summary["overall_score"]
        if score is None:
            raise HTTPException(409, "No graded marks are available for this subject.")
        classification = "Fast Reader" if score >= 75 else "Average Reader" if score >= 50 else "Slow Reader"
        try:
            path = await get_generator().generate_path(
                subject["subject_name"], classification, summary, user_email=student["student_email"]
            )
        except RuntimeError as error:
            raise HTTPException(502, "Unable to generate a study plan.") from error
        return {"learning_path": path}

    @router.put("")
    async def save_subject_path(payload: SubjectPathInput, path: dict):
        student, subject = await context(payload.subject_id)
        if not isinstance(path.get("steps"), list) or not path["steps"]:
            raise HTTPException(422, "A generated study plan is required.")
        async with get_connection() as connection:
            await connection.execute(
                """INSERT INTO student_subject_learning_paths (tenant_id, student_id, subject_id, generated_path)
                   SELECT tenant_id, student_id, %s, %s FROM student_master WHERE student_id=%s
                   ON CONFLICT (tenant_id, student_id, subject_id) DO UPDATE
                   SET generated_path=EXCLUDED.generated_path, updated_at=CURRENT_TIMESTAMP""",
                (subject["subject_id"], Jsonb(path), student["student_id"]),
            )
        return {"saved": True}

    return router
