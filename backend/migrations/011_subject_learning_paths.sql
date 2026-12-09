ALTER TABLE public.sgs_student_learning_profiles
    ADD COLUMN IF NOT EXISTS subject_id BIGINT,
    ALTER COLUMN chapter_id DROP NOT NULL,
    ALTER COLUMN chapter_title DROP NOT NULL,
    ALTER COLUMN reading_time_minutes DROP NOT NULL,
    ALTER COLUMN quiz_score DROP NOT NULL,
    ALTER COLUMN retry_count DROP NOT NULL,
    ALTER COLUMN comprehension_score DROP NOT NULL;
