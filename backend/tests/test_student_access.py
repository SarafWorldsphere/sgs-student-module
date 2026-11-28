import sys
from pathlib import Path
import unittest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from student_access import ACCESS_DENIED, require_student_identifiers


class StudentIdentifierAccessTests(unittest.TestCase):
    def test_complete_profile_is_allowed(self):
        for roll, admission in [("12", "SSS-TEST-798"), (12, "ADM12")]:
            require_student_identifiers({"roll_no": roll, "admission_no": admission})

    def test_either_missing_identifier_is_forbidden(self):
        for field in ("roll_no", "admission_no"):
            for missing in (None, "", " ", "\t\n"):
                with self.subTest(field=field, missing=missing):
                    profile = {"roll_no": "12", "admission_no": "ADM12"}
                    profile[field] = missing
                    with self.assertRaises(HTTPException) as caught:
                        require_student_identifiers(profile)
                    self.assertEqual(caught.exception.status_code, 403)
                    self.assertEqual(caught.exception.detail, ACCESS_DENIED)

    def test_missing_keys_are_forbidden(self):
        with self.assertRaises(HTTPException):
            require_student_identifiers({})

    def test_sgs_existing_policy_is_preserved(self):
        require_student_identifiers({}, 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa')
