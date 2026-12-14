BEGIN;

ALTER TABLE public.file_storage_metadata ADD COLUMN IF NOT EXISTS is_textbook boolean;
ALTER TABLE public.assignment_results ADD COLUMN IF NOT EXISTS submitted_file_s3_url text;

CREATE TABLE IF NOT EXISTS public.student_subject_learning_paths (
    tenant_id uuid NOT NULL,
    student_id bigint NOT NULL,
    subject_id bigint NOT NULL,
    generated_path jsonb NOT NULL CHECK (jsonb_typeof(generated_path) = 'object'),
    updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant_id, student_id, subject_id)
);

ALTER TABLE public.student_subject_learning_paths ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.student_subject_learning_paths FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS student_subject_learning_paths_tenant ON public.student_subject_learning_paths;
CREATE POLICY student_subject_learning_paths_tenant ON public.student_subject_learning_paths
    USING (tenant_id = (SELECT platform.current_tenant_id()))
    WITH CHECK (tenant_id = (SELECT platform.current_tenant_id()));
GRANT SELECT, INSERT, UPDATE ON public.student_subject_learning_paths TO swais_app_user;

COMMIT;
