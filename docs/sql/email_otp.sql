-- Additive PostgreSQL email OTP schema. Run before withdrawal_addresses.sql.
-- No historical financial records are modified; legacy challenges remain stored.
BEGIN;
SELECT pg_advisory_xact_lock(718170206);

DO $$
BEGIN
  IF to_regclass('public.users') IS NULL THEN
    RAISE EXCEPTION 'users table is required before email OTP migration';
  END IF;
END $$;

ALTER TABLE public.users ADD COLUMN IF NOT EXISTS mobile_number varchar(16);
ALTER TABLE public.users ADD COLUMN IF NOT EXISTS email_verified_at timestamptz;
CREATE UNIQUE INDEX IF NOT EXISTS uq_users_mobile_number ON public.users (mobile_number);
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid='public.users'::regclass AND a.attname='mobile_number'
      AND a.attnum>0 AND NOT a.attisdropped AND format_type(a.atttypid,a.atttypmod)='character varying(16)' AND NOT a.attnotnull)
     OR NOT EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid='public.users'::regclass AND a.attname='email_verified_at'
      AND a.attnum>0 AND NOT a.attisdropped AND format_type(a.atttypid,a.atttypmod)='timestamp with time zone' AND NOT a.attnotnull) THEN
    RAISE EXCEPTION 'Incompatible users email OTP columns';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_index i WHERE i.indexrelid=to_regclass('public.uq_users_mobile_number')
      AND i.indrelid='public.users'::regclass AND i.indisunique AND i.indisvalid
      AND pg_get_indexdef(i.indexrelid) ILIKE '%(mobile_number)%') THEN
    RAISE EXCEPTION 'The mobile-number index is incompatible';
  END IF;
END $$;

CREATE TABLE IF NOT EXISTS public.email_otp_challenges (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES public.tenants(id) ON DELETE RESTRICT,
  user_id uuid NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  purpose varchar(20) NOT NULL,
  context_kind varchar(32) NOT NULL,
  context_digest varchar(64),
  code_digest varchar(64) NOT NULL,
  issued_at timestamptz NOT NULL,
  expires_at timestamptz NOT NULL,
  attempt_count integer NOT NULL DEFAULT 0,
  max_attempts integer NOT NULL DEFAULT 5,
  consumed_at timestamptz,
  invalidated_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT email_otp_purpose CHECK (purpose IN ('registration','login','withdrawal')),
  CONSTRAINT email_otp_context_kind CHECK (context_kind IN ('registration','login','withdrawal_address','withdrawal_request','legacy')),
  CONSTRAINT email_otp_attempts CHECK (attempt_count >= 0 AND attempt_count <= max_attempts)
);

ALTER TABLE public.email_otp_challenges ADD COLUMN IF NOT EXISTS context_kind varchar(32);
ALTER TABLE public.email_otp_challenges ADD COLUMN IF NOT EXISTS context_digest varchar(64);
UPDATE public.email_otp_challenges SET context_kind='legacy' WHERE context_kind IS NULL;
ALTER TABLE public.email_otp_challenges ALTER COLUMN context_kind SET NOT NULL;
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='public.email_otp_challenges'::regclass AND conname='email_otp_context_kind') THEN
    ALTER TABLE public.email_otp_challenges ADD CONSTRAINT email_otp_context_kind
      CHECK (context_kind IN ('registration','login','withdrawal_address','withdrawal_request','legacy')) NOT VALID;
    ALTER TABLE public.email_otp_challenges VALIDATE CONSTRAINT email_otp_context_kind;
  ELSIF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='public.email_otp_challenges'::regclass
      AND conname='email_otp_context_kind' AND contype='c' AND convalidated
      AND pg_get_constraintdef(oid) ILIKE '%withdrawal_request%' AND pg_get_constraintdef(oid) ILIKE '%legacy%') THEN
    RAISE EXCEPTION 'Incompatible email OTP context constraint';
  END IF;
END $$;

-- A pre-existing table is not trusted merely because CREATE TABLE IF NOT EXISTS succeeded.
DO $$
DECLARE
  required record;
BEGIN
  FOR required IN SELECT * FROM (VALUES
    ('id','uuid',true),('tenant_id','uuid',true),('user_id','uuid',true),
    ('purpose','character varying(20)',true),('context_kind','character varying(32)',true),
    ('context_digest','character varying(64)',false),('code_digest','character varying(64)',true),
    ('issued_at','timestamp with time zone',true),('expires_at','timestamp with time zone',true),
    ('attempt_count','integer',true),('max_attempts','integer',true),
    ('consumed_at','timestamp with time zone',false),('invalidated_at','timestamp with time zone',false),
    ('created_at','timestamp with time zone',true),('updated_at','timestamp with time zone',true)
  ) AS x(name,type_name,required_not_null)
  LOOP
    IF NOT EXISTS (SELECT 1 FROM pg_attribute a
      WHERE a.attrelid='public.email_otp_challenges'::regclass AND a.attname=required.name
        AND a.attnum>0 AND NOT a.attisdropped AND format_type(a.atttypid,a.atttypmod)=required.type_name
        AND a.attnotnull=required.required_not_null) THEN
      RAISE EXCEPTION 'Incompatible email_otp_challenges column %', required.name;
    END IF;
  END LOOP;
  IF (SELECT count(*) FROM pg_attribute WHERE attrelid='public.email_otp_challenges'::regclass AND attnum>0 AND NOT attisdropped) <> 15 THEN
    RAISE EXCEPTION 'Unexpected email_otp_challenges columns';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='public.email_otp_challenges'::regclass AND contype='c' AND convalidated
      AND pg_get_constraintdef(oid) ILIKE '%registration%' AND pg_get_constraintdef(oid) ILIKE '%withdrawal%')
     OR NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='public.email_otp_challenges'::regclass AND conname='email_otp_context_kind' AND contype='c' AND convalidated)
     OR NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='public.email_otp_challenges'::regclass AND contype='c' AND convalidated
      AND pg_get_constraintdef(oid) ILIKE '%attempt_count%' AND pg_get_constraintdef(oid) ILIKE '%max_attempts%') THEN
    RAISE EXCEPTION 'Email OTP checks are missing or incompatible';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conrelid='public.email_otp_challenges'::regclass AND c.contype='f'
      AND c.conkey=ARRAY[(SELECT attnum FROM pg_attribute WHERE attrelid=c.conrelid AND attname='tenant_id')]::smallint[]
      AND c.confrelid='public.tenants'::regclass AND c.convalidated AND c.confdeltype='r')
     OR NOT EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conrelid='public.email_otp_challenges'::regclass AND c.contype='f'
      AND c.conkey=ARRAY[(SELECT attnum FROM pg_attribute WHERE attrelid=c.conrelid AND attname='user_id')]::smallint[]
      AND c.confrelid='public.users'::regclass AND c.convalidated AND c.confdeltype='r') THEN
    RAISE EXCEPTION 'Email OTP foreign keys are missing or incompatible';
  END IF;
END $$;

CREATE INDEX IF NOT EXISTS ix_email_otp_user_purpose_created ON public.email_otp_challenges(tenant_id,user_id,purpose,created_at);
DO $$
BEGIN
  IF to_regclass('public.uq_email_otp_one_active_purpose') IS NOT NULL THEN
    IF NOT EXISTS (
      SELECT 1 FROM pg_index i WHERE i.indexrelid=to_regclass('public.uq_email_otp_one_active_purpose')
        AND i.indrelid='public.email_otp_challenges'::regclass AND i.indisunique AND i.indisvalid
        AND i.indpred IS NOT NULL AND pg_get_expr(i.indpred,i.indrelid) ILIKE '%consumed_at IS NULL%'
        AND pg_get_expr(i.indpred,i.indrelid) ILIKE '%invalidated_at IS NULL%'
        AND (SELECT string_agg(a.attname,',' ORDER BY k.ord) FROM unnest(i.indkey::smallint[]) WITH ORDINALITY k(attnum,ord)
          JOIN pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=k.attnum WHERE k.ord<=i.indnkeyatts)
          IN ('tenant_id,user_id,purpose','tenant_id,user_id,purpose,context_kind')) THEN
      RAISE EXCEPTION 'Conflicting active OTP index; refusing replacement';
    END IF;
  END IF;
  IF to_regclass('public.ix_email_otp_user_purpose_created') IS NOT NULL AND NOT EXISTS (
      SELECT 1 FROM pg_index i WHERE i.indexrelid='public.ix_email_otp_user_purpose_created'::regclass
        AND i.indrelid='public.email_otp_challenges'::regclass AND NOT i.indisunique AND i.indisvalid
        AND i.indpred IS NULL AND pg_get_indexdef(i.indexrelid) ILIKE '%(tenant_id, user_id, purpose, created_at)%') THEN
    RAISE EXCEPTION 'Conflicting OTP history index';
  END IF;
END $$;
DROP INDEX IF EXISTS public.uq_email_otp_one_active_purpose;
CREATE UNIQUE INDEX uq_email_otp_one_active_purpose ON public.email_otp_challenges(tenant_id,user_id,purpose,context_kind)
  WHERE consumed_at IS NULL AND invalidated_at IS NULL;
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_index i WHERE i.indexrelid='public.uq_email_otp_one_active_purpose'::regclass
    AND i.indrelid='public.email_otp_challenges'::regclass AND i.indisunique AND i.indisvalid
    AND pg_get_indexdef(i.indexrelid) ILIKE '%(tenant_id, user_id, purpose, context_kind)%'
    AND pg_get_expr(i.indpred,i.indrelid) ILIKE '%consumed_at IS NULL%'
    AND pg_get_expr(i.indpred,i.indrelid) ILIKE '%invalidated_at IS NULL%') THEN
    RAISE EXCEPTION 'Active OTP uniqueness index did not validate';
  END IF;
END $$;
COMMIT;
