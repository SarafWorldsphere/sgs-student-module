BEGIN;

-- SSS students may share a family email. Keep the existing rule for other schools.
DO $$
BEGIN
    IF to_regclass('public.student_master_tenant_email_idx') IS NOT NULL THEN
        CREATE UNIQUE INDEX IF NOT EXISTS student_master_tenant_email_other_tenants_idx
            ON public.student_master (tenant_id, student_email)
            WHERE student_email IS NOT NULL
              AND tenant_id <> 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'::uuid;
        DROP INDEX public.student_master_tenant_email_idx;
    END IF;
END
$$;

COMMIT;
