from collections.abc import Callable
import re

import psycopg
from fastapi import APIRouter, HTTPException, Request
from psycopg.rows import dict_row
from performance_summary import classify_score

LEARNING_TEST_CATEGORIES = {
    "weekly_test_marks": r"\bweekly(?:[\s_-]*test)?\b|\bweek[\s_-]*\d+[\s_-]*test\b",
    "monthly_test_marks": r"\bmonthly\b",
    "quarterly_exam_marks": r"\bquarterly\b",
    "half_yearly_exam_marks": r"\bhalf[\s_-]*yearly\b",
}


async def fetch_analysis_rows(student_id: int, get_connection: Callable):
    query = """
        SELECT
            assessment.title,
            assessment.assessment_date,
            assessment.max_marks,
            assessment.subject,
            NULL::bigint AS subject_id,
            result.marks_obtained,
            COALESCE(
                result.percentage,
                CASE
                    WHEN assessment.max_marks > 0
                    THEN ROUND(result.marks_obtained * 100 / assessment.max_marks, 2)
                    ELSE 0
                END
            ) AS percentage,
            CASE WHEN assessment.mock_attempt_id IS NOT NULL
                 THEN 'mock:' || assessment.assessment_id::text END AS attempt_key,
            COALESCE(assessment.assessment_date::timestamp, assessment.created_at) AS sort_date,
            assessment.assessment_id AS sort_id
        FROM sgs_assessment_results result
        INNER JOIN sgs_assessments assessment
          ON assessment.assessment_id = result.assessment_id
        WHERE result.student_id = %s
          AND result.record_status = 'Active'
          AND assessment.record_status = 'Active'
          AND COALESCE(result.is_absent, false) = false
          AND (result.percentage IS NOT NULL OR (result.marks_obtained IS NOT NULL AND assessment.max_marks > 0))
          AND NULLIF(BTRIM(assessment.subject), '') IS NOT NULL
        UNION ALL
        SELECT
            'Quiz - ' || subject.subject_name,
            COALESCE(response.completed_at, response.created_datetime)::date,
            response.total_marks,
            subject.subject_name,
            response.subject_id,
            response.score,
            COALESCE(response.percentage, ROUND(response.score * 100 / NULLIF(response.total_marks, 0), 2)),
            'quiz:' || response.response_id::text,
            COALESCE(response.completed_at, response.created_datetime),
            response.response_id
        FROM sgs_quiz_response response
        JOIN sgs_subject_master subject ON subject.subject_id = response.subject_id
        WHERE response.student_id = %s
          AND response.completed_flag IS TRUE
          AND LOWER(COALESCE(response.record_status, 'Active')) = 'active'
          AND response.score IS NOT NULL
          AND (response.percentage IS NOT NULL OR response.total_marks > 0)
          AND NULLIF(BTRIM(subject.subject_name), '') IS NOT NULL
        ORDER BY sort_date, sort_id;
    """

    try:
        async with get_connection() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(query, (student_id, student_id))
                return await cursor.fetchall()
    except psycopg.errors.UndefinedTable as error:
        raise HTTPException(status_code=500, detail="Assessment analysis tables are missing.") from error
    except psycopg.Error as error:
        raise HTTPException(status_code=500, detail="Unable to fetch student analysis.") from error


def analysis_percentage(row):
    return round(float(row["percentage"] or 0), 2)


def analysis_average(percentages):
    return round(sum(percentages) / len(percentages), 2) if percentages else None


def summarize_learning_performance(student_id, rows, subject=None):
    if subject is not None:
        subject_name = subject["subject_name"].strip().casefold()
        rows = [
            row for row in rows
            if (row["subject_id"] == subject["subject_id"] if row.get("subject_id") is not None
                else row["subject"].strip().casefold() == subject_name)
        ]
    percentages = [analysis_percentage(row) for row in rows]
    overall = analysis_average(percentages)
    metrics = {
        key: analysis_average([
            percentage for row, percentage in zip(rows, percentages)
            if not row.get("attempt_key") and re.search(pattern, row["title"] or "", re.IGNORECASE)
        ])
        for key, pattern in LEARNING_TEST_CATEGORIES.items()
    }
    return {
        "student_id": student_id,
        **metrics,
        "overall_score": overall,
        "classification": classify_score(overall),
    }


def create_student_analysis_router(
    get_connection: Callable,
    fetch_current_student_record: Callable,
    get_verified_student_identity: Callable,
) -> APIRouter:
    router = APIRouter()

    @router.get("/student-analysis")
    async def get_student_analysis(request: Request):
        identity = await get_verified_student_identity(request)
        student = await fetch_current_student_record(identity)
        rows = await fetch_analysis_rows(student["student_id"], get_connection)

        subject_values: dict[str, list[float]] = {}
        test_groups: dict[tuple[str, str, str | None], dict] = {}
        all_percentages: list[float] = []

        for row in rows:
            subject = str(row["subject"]).strip()
            percentage = analysis_percentage(row)
            assessment_date = row["assessment_date"]
            date_value = assessment_date.isoformat() if assessment_date else ""
            title = str(row["title"] or "Assessment").strip()
            suffix = f" - {subject}"
            attempt_key = row["attempt_key"]
            test_name = title[: -len(suffix)] if not attempt_key and title.endswith(suffix) else title

            subject_values.setdefault(subject, []).append(percentage)
            group = test_groups.setdefault(
                (test_name, date_value, attempt_key),
                {
                    "test_name": test_name,
                    "test_key": attempt_key or f"{test_name}:{date_value}",
                    "assessment_date": date_value,
                    "subjects": [],
                    "percentages": [],
                },
            )
            group["subjects"].append(
                {
                    "subject": subject,
                    "marks_obtained": float(row["marks_obtained"] or 0),
                    "max_marks": float(row["max_marks"] or 0),
                    "percentage": percentage,
                }
            )
            group["percentages"].append(percentage)
            all_percentages.append(percentage)

        subject_performance = [
            {
                "subject": subject,
                "average_percentage": round(sum(values) / len(values), 2),
            }
            for subject, values in sorted(subject_values.items())
        ]

        detailed_tests = []
        timeline = []
        for group in test_groups.values():
            average = round(sum(group["percentages"]) / len(group["percentages"]), 2)
            detailed_tests.append(
                {
                    "test_name": group["test_name"],
                    "test_key": group["test_key"],
                    "assessment_date": group["assessment_date"],
                    "average_percentage": average,
                    "subjects": sorted(group["subjects"], key=lambda item: item["subject"]),
                }
            )
            timeline.append(
                {
                    "label": group["test_name"],
                    "assessment_date": group["assessment_date"],
                    "average_percentage": average,
                }
            )

        focus_areas = []
        for item in sorted(subject_performance, key=lambda entry: entry["average_percentage"]):
            current = item["average_percentage"]
            focus_areas.append(
                {
                    "subject": item["subject"],
                    "current_percentage": current,
                    "target_percentage": round(min(100, max(85, current + 8)), 2),
                    "priority": "High" if current < 70 else "Medium" if current < 80 else "Maintain",
                }
            )

        dated_rows = [row for row in rows if row["assessment_date"]]
        academic_year = "2026-27"
        if dated_rows:
            start_year = min(row["assessment_date"] for row in dated_rows).year
            academic_year = f"{start_year}-{str(start_year + 1)[-2:]}"

        return {
            "student": {
                "student_id": student["student_id"],
                "full_name": student["full_name"],
                "student_email": student["student_email"],
                "class_id": student["class_id"],
                "section": student["section"],
                "roll_no": student["roll_no"],
                "admission_no": student["admission_no"],
            },
            "academic_year": academic_year,
            "overall_average": analysis_average(all_percentages) if all_percentages else 0,
            "subject_performance": subject_performance,
            "timeline": timeline,
            "detailed_tests": detailed_tests,
            "focus_areas": focus_areas,
        }

    return router
