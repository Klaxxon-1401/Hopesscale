-- Permanent member withdrawal destination and OTP-verified admin change history.
-- Additive only: historical transactions and their details JSON are untouched.
BEGIN;

CREATE TABLE IF NOT EXISTS withdrawal_addresses (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL,
    user_id uuid NOT NULL,
    network varchar(16) NOT NULL,
    address varchar(128) NOT NULL,
    status varchar(16) NOT NULL DEFAULT 'active',
    verified_at timestamptz NOT NULL,
    verification_challenge_id uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_withdrawal_address_user_tenant
      FOREIGN KEY (user_id, tenant_id) REFERENCES users (id, tenant_id) ON DELETE RESTRICT,
    CONSTRAINT fk_withdrawal_address_otp
      FOREIGN KEY (verification_challenge_id) REFERENCES email_otp_challenges (id) ON DELETE RESTRICT,
    CONSTRAINT uq_withdrawal_address_user UNIQUE (user_id),
    CONSTRAINT uq_withdrawal_address_otp UNIQUE (verification_challenge_id),
    CONSTRAINT withdrawal_address_network CHECK (network IN ('bsc', 'tron')),
    CONSTRAINT withdrawal_address_status CHECK (status = 'active'),
    CONSTRAINT withdrawal_address_length CHECK (length(address) BETWEEN 20 AND 128)
);

CREATE INDEX IF NOT EXISTS ix_withdrawal_address_tenant_status
  ON withdrawal_addresses (tenant_id, status);

CREATE TABLE IF NOT EXISTS withdrawal_address_change_requests (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL,
    user_id uuid NOT NULL,
    status varchar(20) NOT NULL DEFAULT 'pending',
    current_network varchar(16) NOT NULL,
    current_address varchar(128) NOT NULL,
    proposed_network varchar(16) NOT NULL,
    proposed_address varchar(128) NOT NULL,
    otp_verified_at timestamptz NOT NULL,
    otp_challenge_id uuid NOT NULL,
    reviewed_by_id uuid,
    reviewed_at timestamptz,
    rejection_reason text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_withdrawal_address_change_user_tenant
      FOREIGN KEY (user_id, tenant_id) REFERENCES users (id, tenant_id) ON DELETE RESTRICT,
    CONSTRAINT fk_withdrawal_address_change_otp
      FOREIGN KEY (otp_challenge_id) REFERENCES email_otp_challenges (id) ON DELETE RESTRICT,
    CONSTRAINT fk_withdrawal_address_change_reviewer
      FOREIGN KEY (reviewed_by_id) REFERENCES users (id) ON DELETE RESTRICT,
    CONSTRAINT uq_withdrawal_address_change_otp UNIQUE (otp_challenge_id),
    CONSTRAINT withdrawal_address_change_network
      CHECK (current_network IN ('bsc', 'tron') AND proposed_network IN ('bsc', 'tron')),
    CONSTRAINT withdrawal_address_change_status
      CHECK (status IN ('pending', 'approved', 'rejected')),
    CONSTRAINT withdrawal_address_change_current_length
      CHECK (length(current_address) BETWEEN 20 AND 128),
    CONSTRAINT withdrawal_address_change_length
      CHECK (length(proposed_address) BETWEEN 20 AND 128),
    CONSTRAINT withdrawal_address_change_decision_state
      CHECK (
        (status = 'pending' AND reviewed_by_id IS NULL AND reviewed_at IS NULL AND rejection_reason IS NULL)
        OR (status = 'approved' AND reviewed_by_id IS NOT NULL AND reviewed_at IS NOT NULL AND rejection_reason IS NULL)
        OR (status = 'rejected' AND reviewed_by_id IS NOT NULL AND reviewed_at IS NOT NULL
            AND rejection_reason IS NOT NULL AND length(trim(rejection_reason)) > 0)
      )
);

CREATE INDEX IF NOT EXISTS ix_withdrawal_address_change_tenant_status_created
  ON withdrawal_address_change_requests (tenant_id, status, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS uq_withdrawal_address_change_one_pending_per_user
  ON withdrawal_address_change_requests (tenant_id, user_id) WHERE status = 'pending';

DO $$
DECLARE r record;
BEGIN
  FOR r IN SELECT * FROM (VALUES
    ('withdrawal_addresses','id','uuid',true),('withdrawal_addresses','tenant_id','uuid',true),
    ('withdrawal_addresses','user_id','uuid',true),('withdrawal_addresses','network','character varying(16)',true),
    ('withdrawal_addresses','address','character varying(128)',true),('withdrawal_addresses','status','character varying(16)',true),
    ('withdrawal_addresses','verified_at','timestamp with time zone',true),('withdrawal_addresses','verification_challenge_id','uuid',true),
    ('withdrawal_addresses','created_at','timestamp with time zone',true),('withdrawal_addresses','updated_at','timestamp with time zone',true),
    ('withdrawal_address_change_requests','id','uuid',true),('withdrawal_address_change_requests','tenant_id','uuid',true),
    ('withdrawal_address_change_requests','user_id','uuid',true),('withdrawal_address_change_requests','status','character varying(20)',true),
    ('withdrawal_address_change_requests','current_network','character varying(16)',true),('withdrawal_address_change_requests','current_address','character varying(128)',true),
    ('withdrawal_address_change_requests','proposed_network','character varying(16)',true),('withdrawal_address_change_requests','proposed_address','character varying(128)',true),
    ('withdrawal_address_change_requests','otp_verified_at','timestamp with time zone',true),('withdrawal_address_change_requests','otp_challenge_id','uuid',true),
    ('withdrawal_address_change_requests','reviewed_by_id','uuid',false),('withdrawal_address_change_requests','reviewed_at','timestamp with time zone',false),
    ('withdrawal_address_change_requests','rejection_reason','text',false),('withdrawal_address_change_requests','created_at','timestamp with time zone',true),
    ('withdrawal_address_change_requests','updated_at','timestamp with time zone',true)
  ) AS v(table_name,column_name,type_name,not_null)
  LOOP
    IF NOT EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid=to_regclass('public.'||r.table_name)
      AND a.attname=r.column_name AND a.attnum>0 AND NOT a.attisdropped AND format_type(a.atttypid,a.atttypmod)=r.type_name
      AND a.attnotnull=r.not_null) THEN RAISE EXCEPTION 'Incompatible column %.%',r.table_name,r.column_name; END IF;
  END LOOP;
  IF (SELECT count(*) FROM pg_attribute WHERE attrelid='public.withdrawal_addresses'::regclass AND attnum>0 AND NOT attisdropped)<>10
     OR (SELECT count(*) FROM pg_attribute WHERE attrelid='public.withdrawal_address_change_requests'::regclass AND attnum>0 AND NOT attisdropped)<>15 THEN
    RAISE EXCEPTION 'Unexpected withdrawal-address columns';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='public.withdrawal_addresses'::regclass AND conname='withdrawal_address_network' AND contype='c' AND convalidated AND pg_get_constraintdef(oid) ILIKE '%bsc%' AND pg_get_constraintdef(oid) ILIKE '%tron%')
     OR NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='public.withdrawal_addresses'::regclass AND conname='withdrawal_address_status' AND contype='c' AND convalidated AND pg_get_constraintdef(oid) ILIKE '%active%')
     OR NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='public.withdrawal_addresses'::regclass AND conname='withdrawal_address_length' AND contype='c' AND convalidated AND pg_get_constraintdef(oid) ILIKE '%20%' AND pg_get_constraintdef(oid) ILIKE '%128%')
     OR NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='public.withdrawal_address_change_requests'::regclass AND conname='withdrawal_address_change_network' AND contype='c' AND convalidated AND pg_get_constraintdef(oid) ILIKE '%bsc%' AND pg_get_constraintdef(oid) ILIKE '%tron%')
     OR NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='public.withdrawal_address_change_requests'::regclass AND conname='withdrawal_address_change_status' AND contype='c' AND convalidated AND pg_get_constraintdef(oid) ILIKE '%pending%' AND pg_get_constraintdef(oid) ILIKE '%approved%' AND pg_get_constraintdef(oid) ILIKE '%rejected%')
     OR NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='public.withdrawal_address_change_requests'::regclass AND conname='withdrawal_address_change_current_length' AND contype='c' AND convalidated AND pg_get_constraintdef(oid) ILIKE '%20%' AND pg_get_constraintdef(oid) ILIKE '%128%')
     OR NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='public.withdrawal_address_change_requests'::regclass AND conname='withdrawal_address_change_length' AND contype='c' AND convalidated AND pg_get_constraintdef(oid) ILIKE '%20%' AND pg_get_constraintdef(oid) ILIKE '%128%')
     OR NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='public.withdrawal_address_change_requests'::regclass AND conname='withdrawal_address_change_decision_state' AND contype='c' AND convalidated AND pg_get_constraintdef(oid) ILIKE '%pending%' AND pg_get_constraintdef(oid) ILIKE '%approved%' AND pg_get_constraintdef(oid) ILIKE '%rejected%' AND pg_get_constraintdef(oid) ILIKE '%reviewed_by_id%' AND pg_get_constraintdef(oid) ILIKE '%reviewed_at%' AND pg_get_constraintdef(oid) ILIKE '%rejection_reason%') THEN
    RAISE EXCEPTION 'Withdrawal-address checks are incomplete or incompatible';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_index WHERE indexrelid=to_regclass('public.uq_withdrawal_address_change_one_pending_per_user')
      AND indrelid='public.withdrawal_address_change_requests'::regclass AND indisunique AND indisvalid AND indpred IS NOT NULL
      AND pg_get_indexdef(indexrelid) ILIKE '%(tenant_id, user_id)%' AND pg_get_expr(indpred,indrelid) ILIKE '%pending%') THEN
    RAISE EXCEPTION 'Withdrawal-address pending index is incompatible';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_index i WHERE i.indexrelid=to_regclass('public.ix_withdrawal_address_tenant_status')
      AND i.indrelid='public.withdrawal_addresses'::regclass AND NOT i.indisunique AND i.indisvalid AND i.indpred IS NULL
      AND pg_get_indexdef(i.indexrelid) ILIKE '%(tenant_id, status)%')
     OR NOT EXISTS (SELECT 1 FROM pg_index i WHERE i.indexrelid=to_regclass('public.ix_withdrawal_address_change_tenant_status_created')
      AND i.indrelid='public.withdrawal_address_change_requests'::regclass AND NOT i.indisunique AND i.indisvalid AND i.indpred IS NULL
      AND pg_get_indexdef(i.indexrelid) ILIKE '%(tenant_id, status, created_at)%') THEN
    RAISE EXCEPTION 'Withdrawal-address lookup indexes are incompatible';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conrelid='public.withdrawal_addresses'::regclass AND c.contype='f'
      AND c.conname='fk_withdrawal_address_user_tenant' AND c.confrelid='public.users'::regclass AND c.convalidated AND c.confdeltype='r')
     OR NOT EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conrelid='public.withdrawal_addresses'::regclass AND c.contype='f'
      AND c.conname='fk_withdrawal_address_otp' AND c.confrelid='public.email_otp_challenges'::regclass AND c.convalidated AND c.confdeltype='r')
     OR NOT EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conrelid='public.withdrawal_address_change_requests'::regclass AND c.contype='f'
      AND c.conname='fk_withdrawal_address_change_user_tenant' AND c.confrelid='public.users'::regclass AND c.convalidated AND c.confdeltype='r')
     OR NOT EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conrelid='public.withdrawal_address_change_requests'::regclass AND c.contype='f'
      AND c.conname='fk_withdrawal_address_change_otp' AND c.confrelid='public.email_otp_challenges'::regclass AND c.convalidated AND c.confdeltype='r')
     OR NOT EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conrelid='public.withdrawal_address_change_requests'::regclass AND c.contype='f'
      AND c.conname='fk_withdrawal_address_change_reviewer' AND c.confrelid='public.users'::regclass AND c.convalidated AND c.confdeltype='r') THEN
    RAISE EXCEPTION 'Withdrawal-address foreign keys are incompatible';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='public.withdrawal_addresses'::regclass AND conname='uq_withdrawal_address_user' AND contype='u')
     OR NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='public.withdrawal_addresses'::regclass AND conname='uq_withdrawal_address_otp' AND contype='u')
     OR NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='public.withdrawal_address_change_requests'::regclass AND conname='uq_withdrawal_address_change_otp' AND contype='u') THEN
    RAISE EXCEPTION 'Withdrawal-address uniqueness constraints are incompatible';
  END IF;
END $$;

COMMIT;
