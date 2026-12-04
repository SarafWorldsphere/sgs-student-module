BEGIN;

ALTER TABLE public.sgs_file_storage_metadata
    ADD COLUMN IF NOT EXISTS is_textbook boolean NOT NULL DEFAULT false;

COMMIT;
