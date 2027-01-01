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
    CONSTRAINT profile_change_status
        CHECK (status IN ('pending', 'approved', 'rejected')),
    CONSTRAINT profile_change_decision_state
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
       OR NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'profile_change_status'
                   AND conrelid = 'profile_change_requests'::regclass AND contype = 'c')
       OR NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'profile_change_decision_state'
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

-- Exact structural validation also runs on repeat execution. A table or marker
-- with a matching name but different types/nullability is never accepted.
DO $$
DECLARE r record;
BEGIN
  FOR r IN SELECT * FROM (VALUES
    ('id','uuid',true),('tenant_id','uuid',true),('user_id','uuid',true),('status','character varying(20)',true),
    ('original_full_name','character varying(80)',true),('original_email','character varying(255)',true),
    ('original_mobile_number','character varying(16)',false),('requested_full_name','character varying(80)',true),
    ('requested_email','character varying(255)',true),('requested_mobile_number','character varying(16)',true),
    ('reviewed_by_id','uuid',false),('reviewed_at','timestamp with time zone',false),('review_note','text',false),
    ('created_at','timestamp with time zone',true),('updated_at','timestamp with time zone',true)
  ) AS v(name,type_name,not_null)
  LOOP
    IF NOT EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid='public.profile_change_requests'::regclass
      AND a.attname=r.name AND a.attnum>0 AND NOT a.attisdropped AND format_type(a.atttypid,a.atttypmod)=r.type_name
      AND a.attnotnull=r.not_null) THEN RAISE EXCEPTION 'Incompatible profile_change_requests column %',r.name; END IF;
  END LOOP;
  IF (SELECT count(*) FROM pg_attribute WHERE attrelid='public.profile_change_requests'::regclass AND attnum>0 AND NOT attisdropped)<>15
     OR NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='public.profile_change_requests'::regclass AND conname='profile_change_status' AND contype='c' AND convalidated AND pg_get_constraintdef(oid) ILIKE '%pending%approved%rejected%')
     OR NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='public.profile_change_requests'::regclass AND conname='profile_change_decision_state' AND contype='c' AND convalidated
       AND pg_get_constraintdef(oid) ILIKE '%pending%' AND pg_get_constraintdef(oid) ILIKE '%approved%'
       AND pg_get_constraintdef(oid) ILIKE '%rejected%' AND pg_get_constraintdef(oid) ILIKE '%reviewed_at%'
       AND pg_get_constraintdef(oid) ILIKE '%reviewed_by_id%')
     OR NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='public.profile_change_requests'::regclass AND conname='fk_profile_change_user_tenant' AND contype='f' AND convalidated AND confdeltype='r')
     OR NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='public.profile_change_requests'::regclass AND conname='fk_profile_change_reviewer' AND contype='f' AND convalidated AND confdeltype='r') THEN
    RAISE EXCEPTION 'profile_change_requests constraints or columns are incompatible';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_index i WHERE i.indexrelid=to_regclass('public.ix_profile_change_tenant_status_created')
      AND i.indrelid='public.profile_change_requests'::regclass AND i.indisvalid AND NOT i.indisunique AND i.indpred IS NULL
      AND pg_get_indexdef(i.indexrelid) ILIKE '%(tenant_id, status, created_at)%') THEN
    RAISE EXCEPTION 'profile_change_requests lookup index is incompatible';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_index i WHERE i.indexrelid=to_regclass('public.uq_profile_change_one_pending_per_member')
      AND i.indrelid='public.profile_change_requests'::regclass AND i.indisunique AND i.indisvalid AND i.indpred IS NOT NULL
      AND pg_get_indexdef(i.indexrelid) ILIKE '%(tenant_id, user_id)%' AND pg_get_expr(i.indpred,i.indrelid) ILIKE '%pending%') THEN
    RAISE EXCEPTION 'profile_change_requests pending uniqueness index is incompatible';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conrelid='public.profile_change_requests'::regclass
      AND c.conname='fk_profile_change_user_tenant' AND c.contype='f' AND c.convalidated
      AND c.confrelid='public.users'::regclass AND c.confdeltype='r'
      AND pg_get_constraintdef(c.oid) ILIKE '%(user_id, tenant_id)%REFERENCES users(id, tenant_id)%')
     OR NOT EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conrelid='public.profile_change_requests'::regclass
      AND c.conname='fk_profile_change_reviewer' AND c.contype='f' AND c.convalidated
      AND c.confrelid='public.users'::regclass AND c.confdeltype='r'
      AND pg_get_constraintdef(c.oid) ILIKE '%(reviewed_by_id)%REFERENCES users(id)%') THEN
    RAISE EXCEPTION 'profile_change_requests foreign keys are incompatible';
  END IF;
END $$;

COMMIT;
