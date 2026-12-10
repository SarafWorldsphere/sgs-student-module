ALTER TABLE public.sgs_student_saved_tests
    ADD COLUMN IF NOT EXISTS saved_progress jsonb;
