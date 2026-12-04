BEGIN;

ALTER TABLE public.sgs_assessments
    ADD COLUMN IF NOT EXISTS mock_attempt_id uuid UNIQUE,
    ALTER COLUMN teacher_id DROP NOT NULL;

ALTER TABLE public.sgs_assessments
    ADD CONSTRAINT assessment_teacher_or_mock
    CHECK (teacher_id IS NOT NULL OR mock_attempt_id IS NOT NULL);

COMMIT;
