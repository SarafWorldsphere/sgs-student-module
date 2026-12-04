-- SGS staging only. Run after 006_study_material_textbook_flag.sql.
-- IDs were verified against the Social Studies and Science chapter files
-- and the imported Telugu textbook batches in SGS staging.
BEGIN;

WITH textbooks AS (
    SELECT f.file_id
    FROM public.sgs_file_storage_metadata f
    JOIN public.sgs_chapter_master c ON c.chapter_id = f.entity_id
    JOIN public.sgs_subject_master s ON s.subject_id = c.subject_id
    WHERE UPPER(BTRIM(f.entity_type)) = 'CHAPTER_STUDY_MATERIAL'
      AND (
          (f.file_id BETWEEN 1 AND 7 AND f.entity_id = f.file_id + 36
           AND s.subject_name = 'Social Studies')
          OR (f.file_id = 17 AND f.entity_id = 51 AND s.subject_name = 'Science')
          OR (f.file_id BETWEEN 29 AND 99 AND s.subject_name = 'Telugu'
              AND f.created_user_id IS NULL AND f.uploaded_by IS NULL)
      )
)
UPDATE public.sgs_file_storage_metadata f
SET is_textbook = true
FROM textbooks
WHERE f.file_id = textbooks.file_id
  AND NOT f.is_textbook;

COMMIT;
