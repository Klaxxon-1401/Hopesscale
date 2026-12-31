-- Additive schema for member profile change requests.
-- Run as one PostgreSQL transaction. This does not update users or financial data.
BEGIN;

CREATE TABLE IF NOT EXISTS profile_change_requests (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL,
    user_id uuid NOT NULL,
    status varchar(20) NOT NULL DEFAULT 'pending',
    original_full_name varchar(80) NOT NULL,
    original_email varchar(255) NOT NULL,
    original_mobile_number varchar(16),
    requested_full_name varchar(80) NOT NULL,
    requested_email varchar(255) NOT NULL,
    requested_mobile_number varchar(16) NOT NULL,
    reviewed_by_id uuid,
    reviewed_at timestamptz,
    review_note text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_profile_change_user_tenant
        FOREIGN KEY (user_id, tenant_id) REFERENCES users (id, tenant_id) ON DELETE RESTRICT,
    CONSTRAINT fk_profile_change_reviewer
        FOREIGN KEY (reviewed_by_id) REFERENCES users (id) ON DELETE RESTRICT,
    CONSTRAINT ck_profile_change_requests_profile_change_status
        CHECK (status IN ('pending', 'approved', 'rejected')),
    CONSTRAINT ck_profile_change_requests_profile_change_decision_state
        CHECK (
            (status = 'pending' AND reviewed_at IS NULL AND reviewed_by_id IS NULL)
            OR (status IN ('approved', 'rejected') AND reviewed_at IS NOT NULL AND reviewed_by_id IS NOT NULL)
        )
);

CREATE INDEX IF NOT EXISTS ix_profile_change_tenant_status_created
    ON profile_change_requests (tenant_id, status, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS uq_profile_change_one_pending_per_member
    ON profile_change_requests (tenant_id, user_id) WHERE status = 'pending';

-- IF NOT EXISTS alone does not prove compatibility. Abort the whole transaction
-- if a pre-existing table or index has an incomplete definition.
DO $$
BEGIN
    IF (SELECT count(*) FROM information_schema.columns
        WHERE table_schema = current_schema() AND table_name = 'profile_change_requests'
          AND column_name IN ('id','tenant_id','user_id','status','original_full_name',
            'original_email','original_mobile_number','requested_full_name','requested_email',
            'requested_mobile_number','reviewed_by_id','reviewed_at','review_note','created_at','updated_at')) <> 15 THEN
        RAISE EXCEPTION 'profile_change_requests has an incomplete or incompatible column set';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'fk_profile_change_user_tenant'
                   AND conrelid = 'profile_change_requests'::regclass AND contype = 'f')
       OR NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'fk_profile_change_reviewer'
                   AND conrelid = 'profile_change_requests'::regclass AND contype = 'f')
       OR NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_profile_change_requests_profile_change_status'
                   AND conrelid = 'profile_change_requests'::regclass AND contype = 'c')
       OR NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_profile_change_requests_profile_change_decision_state'
                   AND conrelid = 'profile_change_requests'::regclass AND contype = 'c') THEN
        RAISE EXCEPTION 'profile_change_requests constraints are incomplete or incompatible';
    END IF;
    IF NOT EXISTS (
        SELECT 1
        FROM pg_index i
        JOIN pg_class idx ON idx.oid = i.indexrelid
        JOIN pg_namespace ns ON ns.oid = idx.relnamespace
        WHERE ns.nspname = current_schema()
          AND idx.relname = 'uq_profile_change_one_pending_per_member'
          AND i.indrelid = 'profile_change_requests'::regclass
          AND i.indisunique
          AND i.indpred IS NOT NULL
          AND pg_get_expr(i.indpred, i.indrelid) ILIKE '%status%'
          AND pg_get_expr(i.indpred, i.indrelid) ILIKE '%pending%'
          AND pg_get_indexdef(i.indexrelid) ILIKE '%(tenant_id, user_id)%'
    ) THEN
        RAISE EXCEPTION 'profile_change_requests pending uniqueness index is missing or incompatible';
    END IF;
END $$;

COMMIT;
