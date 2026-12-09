ALTER TABLE public.sgs_assignment_results
    ADD COLUMN IF NOT EXISTS submitted_file_s3_url TEXT;
