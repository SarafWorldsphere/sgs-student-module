BEGIN;

CREATE TABLE IF NOT EXISTS public.sgs_student_saved_tests (
    test_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    student_id bigint NOT NULL REFERENCES public.sgs_student_master(student_id) ON DELETE CASCADE,
    chapter_id bigint NOT NULL,
    subject_id bigint,
    chapter_title text NOT NULL,
    test_type text NOT NULL CHECK (test_type IN ('quiz', 'mock')),
    questions jsonb NOT NULL CHECK (jsonb_typeof(questions) = 'array'),
    duration_minutes integer NOT NULL CHECK (duration_minutes > 0),
    saved_at timestamptz
);

CREATE INDEX IF NOT EXISTS sgs_student_saved_tests_student_id_test_type_saved_at_idx
    ON public.sgs_student_saved_tests (student_id, test_type, saved_at DESC)
    WHERE saved_at IS NOT NULL;

ALTER TABLE public.sgs_quiz_response
    ADD COLUMN IF NOT EXISTS saved_test_id bigint REFERENCES public.sgs_student_saved_tests(test_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS saved_practice_attempt_id uuid;
CREATE UNIQUE INDEX IF NOT EXISTS sgs_quiz_response_student_id_saved_practice_attempt_id_key
    ON public.sgs_quiz_response (student_id, saved_practice_attempt_id);
ALTER TABLE public.sgs_assessments
    ADD COLUMN IF NOT EXISTS saved_test_id bigint REFERENCES public.sgs_student_saved_tests(test_id) ON DELETE SET NULL;

COMMIT;
