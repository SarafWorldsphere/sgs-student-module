# SSS Student Dashboard parity

This change ports the SGS Student Dashboard flows to the SaaS schema. The SSS
school's assessment names and marks come from its database. The subject learning
path requires the signed student selection issued by the SaaS login app.

## Before deployment

- Configure the same `STUDENT_SELECTION_SECRET` in the SSS login service and
  Student API. Configure `STUDENT_MOCK_TEST_SECRET` for the Student API.
- Check migration history in the target `saraswati` database. Apply pending migrations in this order:
  1. `005_allow_sss_shared_student_email.sql`
  2. `006_saas_student_parity.sql`
  3. `007_saas_saved_practice.sql`
- Set `is_textbook` explicitly on verified textbook and faculty PDF mappings.
  Unclassified rows are omitted from the textbook and faculty views. Where only
  a chapter_content PDF URL exists, verify and map that file to the chapter in
  file_storage_metadata before marking it as a textbook.
- Configure the Student API S3 bucket and permissions for the tenant-scoped
  submissions prefix. Existing submission blobs remain in the database.

## Acceptance checks

Verify the school and student selection on both SaaS hosts. With an SSS
student, check a subject with assessment results and a subject with no results,
save and reload the learning path, and validate that a different student cannot
read it. When verified PDFs are available, open a chapter, filter faculty study
material, and generate, save, resume and submit a Quiz and Mock Test. Verify
attempt history and re-submission behavior. Confirm a new assignment PDF goes
to the current tenant's S3 prefix. Check the notification count, translator,
Student Analysis, My Progress, and Competitive Exams.
