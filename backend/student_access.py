from fastapi import HTTPException

ACCESS_DENIED = (
    "You are not authorized to access the Student dashboard. "
    "Please contact your school administrator."
)


SSS_TENANT_ID = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"


def require_student_identifiers(student: dict, tenant_id: str = SSS_TENANT_ID) -> None:
    if str(tenant_id) != SSS_TENANT_ID:
        return
    if any(student.get(field) is None or not str(student[field]).strip()
           for field in ("roll_no", "admission_no")):
        raise HTTPException(status_code=403, detail=ACCESS_DENIED)
