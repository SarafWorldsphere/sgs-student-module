BEGIN;
CREATE TABLE IF NOT EXISTS public.student_saved_tests (
    test_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id uuid NOT NULL,
    student_id bigint NOT NULL,
    chapter_id bigint NOT NULL,
    subject_id bigint NOT NULL,
    chapter_title text NOT NULL,
    test_type text NOT NULL CHECK (test_type IN ('quiz', 'mock')),
    questions jsonb NOT NULL CHECK (jsonb_typeof(questions) = 'array'),
    duration_minutes integer NOT NULL CHECK (duration_minutes > 0),
    saved_at timestamptz,
    saved_progress jsonb,
    UNIQUE (tenant_id, test_id),
    FOREIGN KEY (tenant_id, student_id) REFERENCES public.student_master (tenant_id, student_id),
    FOREIGN KEY (tenant_id, chapter_id) REFERENCES public.chapter_master (tenant_id, chapter_id),
    FOREIGN KEY (tenant_id, subject_id) REFERENCES public.subject_master (tenant_id, subject_id)
);
ALTER TABLE public.student_saved_tests ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.student_saved_tests FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON public.student_saved_tests;
CREATE POLICY tenant_isolation ON public.student_saved_tests
    USING (tenant_id = (SELECT platform.current_tenant_id()))
    WITH CHECK (tenant_id = (SELECT platform.current_tenant_id()));
GRANT SELECT, INSERT, UPDATE ON public.student_saved_tests TO swais_app_user;
GRANT USAGE, SELECT ON SEQUENCE public.student_saved_tests_test_id_seq TO swais_app_user;
CREATE INDEX IF NOT EXISTS student_saved_tests_library
    ON public.student_saved_tests (tenant_id, student_id, test_type, saved_at DESC);

ALTER TABLE public.quiz_response
    ADD COLUMN IF NOT EXISTS saved_test_id bigint,
    ADD COLUMN IF NOT EXISTS saved_practice_attempt_id uuid;
CREATE UNIQUE INDEX IF NOT EXISTS quiz_response_saved_attempt
    ON public.quiz_response (tenant_id, student_id, saved_practice_attempt_id);
ALTER TABLE public.assessments
    ADD COLUMN IF NOT EXISTS saved_test_id bigint,
    ADD COLUMN IF NOT EXISTS mock_attempt_id uuid,
    ALTER COLUMN teacher_id DROP NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS assessments_mock_attempt
    ON public.assessments (tenant_id, mock_attempt_id);
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conrelid='public.assessments'::regclass
                     AND conname='assessment_teacher_or_mock') THEN
        ALTER TABLE public.assessments ADD CONSTRAINT assessment_teacher_or_mock
            CHECK (teacher_id IS NOT NULL OR mock_attempt_id IS NOT NULL);
    END IF;
END
$$;
COMMIT;
