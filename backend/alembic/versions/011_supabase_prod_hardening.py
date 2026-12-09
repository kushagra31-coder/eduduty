"""Supabase production hardening: extensions search_path, complete table RLS, and indexes

Revision ID: 011_supabase_prod_hardening
Revises: 010_retire_insecure_dev_key
Create Date: 2026-12-07 12:45:00.000000

"""
from typing import Sequence, Union
from alembic import op


revision: str = '011_supabase_prod_hardening'
down_revision: Union[str, None] = '010_retire_insecure_dev_key'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

REMAINING_PUBLIC_TABLES = [
    "faculty",
    "subjects",
    "system_rules",
    "rooms",
    "mst_exams",
    "timetable_versions",
    "users",
    "attendance_records",
    "mst_attempts",
    "seats",
    "faculty_timetable",
    "duty_replacements",
    "audit_logs",
]


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    # 1. Ensure eduduty_rls_owner membership for non-superuser postgres (Supabase compatibility)
    op.execute("""
        DO $r$
        BEGIN
            GRANT eduduty_rls_owner TO CURRENT_USER;
        EXCEPTION WHEN OTHERS THEN
            NULL;
        END $r$;
    """)

    # 2. Include Supabase's `extensions` schema in search_path so pgcrypto.hmac resolves reliably
    op.execute("""
        CREATE OR REPLACE FUNCTION auth_internal.verify_identity_context()
        RETURNS TABLE(v_user_id int, v_faculty_id int, v_role text, is_valid boolean)
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, extensions
        AS $$
        DECLARE
            raw_uid text;
            raw_fac text;
            raw_role text;
            raw_ts text;
            raw_nonce text;
            raw_sig text;
            ctx_ts bigint;
            now_ts bigint;
            canonical_payload text;
            expected_sig text;
            parsed_uid int;
            parsed_fac int;
            key_rec RECORD;
            sig_matched boolean := false;
        BEGIN
            raw_uid := current_setting('app.current_user_id', true);
            raw_fac := current_setting('app.current_faculty_id', true);
            raw_role := LOWER(TRIM(COALESCE(current_setting('app.current_user_role', true), '')));
            raw_ts := current_setting('app.current_context_issued_at', true);
            raw_nonce := current_setting('app.current_context_nonce', true);
            raw_sig := current_setting('app.current_context_signature', true);

            IF raw_uid IS NULL OR raw_uid = '' OR
               raw_role IS NULL OR raw_role = '' OR
               raw_ts IS NULL OR raw_ts = '' OR
               raw_nonce IS NULL OR raw_nonce = '' OR
               raw_sig IS NULL OR raw_sig = '' THEN
                RETURN QUERY SELECT NULL::int, NULL::int, NULL::text, false;
                RETURN;
            END IF;

            BEGIN
                ctx_ts := raw_ts::bigint;
            EXCEPTION WHEN OTHERS THEN
                RETURN QUERY SELECT NULL::int, NULL::int, NULL::text, false;
                RETURN;
            END;

            now_ts := EXTRACT(EPOCH FROM clock_timestamp())::bigint;
            IF ctx_ts > now_ts + 30 OR ctx_ts < now_ts - 120 THEN
                RETURN QUERY SELECT NULL::int, NULL::int, NULL::text, false;
                RETURN;
            END IF;

            canonical_payload := raw_uid || ':' || COALESCE(raw_fac, '') || ':' || raw_role || ':' || raw_ts || ':' || raw_nonce;

            FOR key_rec IN (
                SELECT secret_key
                FROM auth_internal.context_signing_key
                WHERE active = true
                ORDER BY key_id DESC
            ) LOOP
                IF key_rec.secret_key IS NULL OR
                   TRIM(key_rec.secret_key) = '' OR
                   length(key_rec.secret_key) < 32 OR
                   key_rec.secret_key = 'eduduty_insecure_default_hmac_secret_for_dev_only_32b' THEN
                    CONTINUE;
                END IF;

                expected_sig := encode(hmac(canonical_payload::bytea, key_rec.secret_key::bytea, 'sha256'), 'hex');
                IF LOWER(raw_sig) = LOWER(expected_sig) THEN
                    sig_matched := true;
                    EXIT;
                END IF;
            END LOOP;

            IF NOT sig_matched THEN
                RETURN QUERY SELECT NULL::int, NULL::int, NULL::text, false;
                RETURN;
            END IF;

            BEGIN
                parsed_uid := raw_uid::int;
            EXCEPTION WHEN OTHERS THEN
                RETURN QUERY SELECT NULL::int, NULL::int, NULL::text, false;
                RETURN;
            END;

            IF raw_fac IS NOT NULL AND raw_fac <> '' THEN
                BEGIN
                    parsed_fac := raw_fac::int;
                EXCEPTION WHEN OTHERS THEN
                    RETURN QUERY SELECT NULL::int, NULL::int, NULL::text, false;
                    RETURN;
                END;
            ELSE
                parsed_fac := NULL;
            END IF;

            RETURN QUERY SELECT parsed_uid, parsed_fac, raw_role, true;
        END;
        $$;
    """)

    op.execute("GRANT CREATE ON SCHEMA auth_internal TO eduduty_rls_owner;")
    op.execute("ALTER FUNCTION auth_internal.verify_identity_context() OWNER TO eduduty_rls_owner;")
    op.execute("REVOKE CREATE ON SCHEMA auth_internal FROM eduduty_rls_owner;")
    op.execute("REVOKE EXECUTE ON FUNCTION auth_internal.verify_identity_context() FROM PUBLIC, ai_reader;")
    op.execute("GRANT EXECUTE ON FUNCTION auth_internal.verify_identity_context() TO eduduty_rls_owner, postgres;")

    # 3. Enable RLS on all remaining public tables (blocks PostgREST anon/authenticated access by default)
    for tbl in REMAINING_PUBLIC_TABLES:
        op.execute(f"ALTER TABLE public.{tbl} ENABLE ROW LEVEL SECURITY;")
        op.execute(f"DROP POLICY IF EXISTS rls_{tbl}_admin_owner ON public.{tbl};")
        op.execute(
            f"CREATE POLICY rls_{tbl}_admin_owner ON public.{tbl} "
            f"FOR ALL TO postgres USING (true) WITH CHECK (true);"
        )

    # 4. Allow eduduty_rls_owner to evaluate timetable scope inside SECURITY DEFINER helpers
    op.execute("DROP POLICY IF EXISTS rls_faculty_timetable_definer_owner ON public.faculty_timetable;")
    op.execute(
        "CREATE POLICY rls_faculty_timetable_definer_owner ON public.faculty_timetable "
        "FOR SELECT TO eduduty_rls_owner USING (true);"
    )
    op.execute("DROP POLICY IF EXISTS rls_timetable_versions_definer_owner ON public.timetable_versions;")
    op.execute(
        "CREATE POLICY rls_timetable_versions_definer_owner ON public.timetable_versions "
        "FOR SELECT TO eduduty_rls_owner USING (true);"
    )

    # 4b. Allow verified ai_reader sessions to read reference tables joined by security_invoker views
    # (Column-level grants from provision_ai_reader.sql still constrain exact projected columns;
    #  PostgREST anon/authenticated roles remain denied.)
    for ref_tbl in ("mst_exams", "rooms", "faculty"):
        op.execute(f"DROP POLICY IF EXISTS rls_{ref_tbl}_ai_reader_ref ON public.{ref_tbl};")
        op.execute(
            f"CREATE POLICY rls_{ref_tbl}_ai_reader_ref ON public.{ref_tbl} "
            f"FOR SELECT TO ai_reader USING (can_current_user_access_duty_roster());"
        )

    # 5. Production performance indexes on high-traffic foreign keys
    op.execute("CREATE INDEX IF NOT EXISTS ix_attendance_records_student_id ON public.attendance_records (student_id);")
    op.execute("CREATE INDEX IF NOT EXISTS ix_mst_eligibility_exam_id ON public.mst_eligibility (mst_exam_id);")
    op.execute("CREATE INDEX IF NOT EXISTS ix_faculty_timetable_lookup ON public.faculty_timetable (faculty_id, class_id, timetable_version_id);")
    op.execute("CREATE INDEX IF NOT EXISTS ix_invigilation_duties_exam_faculty ON public.invigilation_duties (mst_exam_id, faculty_id);")
    op.execute("CREATE INDEX IF NOT EXISTS ix_audit_logs_changed_at ON public.audit_logs (changed_at DESC);")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute("DROP INDEX IF EXISTS public.ix_audit_logs_changed_at;")
    op.execute("DROP INDEX IF EXISTS public.ix_invigilation_duties_exam_faculty;")
    op.execute("DROP INDEX IF EXISTS public.ix_faculty_timetable_lookup;")
    op.execute("DROP INDEX IF EXISTS public.ix_mst_eligibility_exam_id;")
    op.execute("DROP INDEX IF EXISTS public.ix_attendance_records_student_id;")

    for ref_tbl in ("mst_exams", "rooms", "faculty"):
        op.execute(f"DROP POLICY IF EXISTS rls_{ref_tbl}_ai_reader_ref ON public.{ref_tbl};")

    op.execute("DROP POLICY IF EXISTS rls_timetable_versions_definer_owner ON public.timetable_versions;")
    op.execute("DROP POLICY IF EXISTS rls_faculty_timetable_definer_owner ON public.faculty_timetable;")

    for tbl in REMAINING_PUBLIC_TABLES:
        op.execute(f"DROP POLICY IF EXISTS rls_{tbl}_admin_owner ON public.{tbl};")
        op.execute(f"ALTER TABLE public.{tbl} DISABLE ROW LEVEL SECURITY;")

    op.execute("""
        CREATE OR REPLACE FUNCTION auth_internal.verify_identity_context()
        RETURNS TABLE(v_user_id int, v_faculty_id int, v_role text, is_valid boolean)
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
        DECLARE
            raw_uid text;
            raw_fac text;
            raw_role text;
            raw_ts text;
            raw_nonce text;
            raw_sig text;
            ctx_ts bigint;
            now_ts bigint;
            canonical_payload text;
            expected_sig text;
            parsed_uid int;
            parsed_fac int;
            key_rec RECORD;
            sig_matched boolean := false;
        BEGIN
            raw_uid := current_setting('app.current_user_id', true);
            raw_fac := current_setting('app.current_faculty_id', true);
            raw_role := LOWER(TRIM(COALESCE(current_setting('app.current_user_role', true), '')));
            raw_ts := current_setting('app.current_context_issued_at', true);
            raw_nonce := current_setting('app.current_context_nonce', true);
            raw_sig := current_setting('app.current_context_signature', true);

            IF raw_uid IS NULL OR raw_uid = '' OR
               raw_role IS NULL OR raw_role = '' OR
               raw_ts IS NULL OR raw_ts = '' OR
               raw_nonce IS NULL OR raw_nonce = '' OR
               raw_sig IS NULL OR raw_sig = '' THEN
                RETURN QUERY SELECT NULL::int, NULL::int, NULL::text, false;
                RETURN;
            END IF;

            BEGIN
                ctx_ts := raw_ts::bigint;
            EXCEPTION WHEN OTHERS THEN
                RETURN QUERY SELECT NULL::int, NULL::int, NULL::text, false;
                RETURN;
            END;

            now_ts := EXTRACT(EPOCH FROM clock_timestamp())::bigint;
            IF ctx_ts > now_ts + 30 OR ctx_ts < now_ts - 120 THEN
                RETURN QUERY SELECT NULL::int, NULL::int, NULL::text, false;
                RETURN;
            END IF;

            canonical_payload := raw_uid || ':' || COALESCE(raw_fac, '') || ':' || raw_role || ':' || raw_ts || ':' || raw_nonce;

            FOR key_rec IN (
                SELECT secret_key
                FROM auth_internal.context_signing_key
                WHERE active = true
                ORDER BY key_id DESC
            ) LOOP
                IF key_rec.secret_key IS NULL OR
                   TRIM(key_rec.secret_key) = '' OR
                   length(key_rec.secret_key) < 32 OR
                   key_rec.secret_key = 'eduduty_insecure_default_hmac_secret_for_dev_only_32b' THEN
                    CONTINUE;
                END IF;

                expected_sig := encode(hmac(canonical_payload::bytea, key_rec.secret_key::bytea, 'sha256'), 'hex');
                IF LOWER(raw_sig) = LOWER(expected_sig) THEN
                    sig_matched := true;
                    EXIT;
                END IF;
            END LOOP;

            IF NOT sig_matched THEN
                RETURN QUERY SELECT NULL::int, NULL::int, NULL::text, false;
                RETURN;
            END IF;

            BEGIN
                parsed_uid := raw_uid::int;
            EXCEPTION WHEN OTHERS THEN
                RETURN QUERY SELECT NULL::int, NULL::int, NULL::text, false;
                RETURN;
            END;

            IF raw_fac IS NOT NULL AND raw_fac <> '' THEN
                BEGIN
                    parsed_fac := raw_fac::int;
                EXCEPTION WHEN OTHERS THEN
                    RETURN QUERY SELECT NULL::int, NULL::int, NULL::text, false;
                    RETURN;
                END;
            ELSE
                parsed_fac := NULL;
            END IF;

            RETURN QUERY SELECT parsed_uid, parsed_fac, raw_role, true;
        END;
        $$;
    """)
    op.execute("GRANT CREATE ON SCHEMA auth_internal TO eduduty_rls_owner;")
    op.execute("ALTER FUNCTION auth_internal.verify_identity_context() OWNER TO eduduty_rls_owner;")
    op.execute("REVOKE CREATE ON SCHEMA auth_internal FROM eduduty_rls_owner;")
    op.execute("REVOKE EXECUTE ON FUNCTION auth_internal.verify_identity_context() FROM PUBLIC, ai_reader;")
    op.execute("GRANT EXECUTE ON FUNCTION auth_internal.verify_identity_context() TO eduduty_rls_owner, postgres;")
