-- Hopesscale Phase B: separate referral-set ownership from financial tenancy.
-- PostgreSQL 18. Apply after referral_level_sets.sql with the application stopped.
-- Additive: no user tenant, balance, transaction, deposit snapshot, award or history is moved.
BEGIN;

-- This table belongs to the existing commission model but was not created by
-- referral_level_sets.sql. Create it only when absent; never replace its rows.
CREATE TABLE IF NOT EXISTS deposit_referral_commissions (
  id uuid NOT NULL,
  tenant_id uuid NOT NULL,
  beneficiary_id uuid NOT NULL,
  beneficiary_tenant_id uuid,
  source_user_id uuid NOT NULL,
  deposit_id uuid NOT NULL,
  transaction_id uuid NOT NULL,
  level integer NOT NULL,
  rate_bps integer NOT NULL,
  amount_cents bigint NOT NULL,
  created_at timestamptz NOT NULL,
  updated_at timestamptz NOT NULL,
  CONSTRAINT pk_deposit_referral_commissions PRIMARY KEY(id),
  CONSTRAINT uq_deposit_commission_beneficiary UNIQUE(deposit_id,beneficiary_id),
  CONSTRAINT uq_deposit_referral_commissions_transaction_id UNIQUE(transaction_id),
  CONSTRAINT ck_deposit_referral_commissions_deposit_commission_level_range CHECK(level>=1 AND level<=5),
  CONSTRAINT ck_deposit_referral_commissions_deposit_commission_rate_range CHECK(rate_bps>=0 AND rate_bps<=10000),
  CONSTRAINT ck_deposit_referral_commissions_deposit_commission_amount_nonnegative CHECK(amount_cents>=0),
  CONSTRAINT fk_deposit_referral_commissions_tenant_id_tenants FOREIGN KEY(tenant_id)
    REFERENCES tenants(id) ON DELETE RESTRICT,
  CONSTRAINT fk_deposit_commission_source_tenant FOREIGN KEY(deposit_id,tenant_id)
    REFERENCES transactions(id,tenant_id) ON DELETE RESTRICT,
  CONSTRAINT fk_deposit_commission_source_user_tenant FOREIGN KEY(source_user_id,tenant_id)
    REFERENCES users(id,tenant_id) ON DELETE RESTRICT,
  CONSTRAINT fk_deposit_commission_beneficiary FOREIGN KEY(beneficiary_id)
    REFERENCES users(id) ON DELETE RESTRICT,
  CONSTRAINT fk_deposit_commission_beneficiary_tenant FOREIGN KEY(beneficiary_id,beneficiary_tenant_id)
    REFERENCES users(id,tenant_id) ON DELETE RESTRICT,
  CONSTRAINT fk_deposit_commission_transaction FOREIGN KEY(transaction_id)
    REFERENCES transactions(id) ON DELETE RESTRICT,
  CONSTRAINT fk_deposit_commission_transaction_tenant FOREIGN KEY(transaction_id,beneficiary_tenant_id)
    REFERENCES transactions(id,tenant_id) ON DELETE RESTRICT
);

DO $$
DECLARE
  schema_prefix text := current_schema() || '.';
  schema_marker text;
BEGIN
  IF to_regclass(schema_prefix || 'referral_level_sets') IS NULL
     OR to_regclass(schema_prefix || 'referral_memberships') IS NULL
     OR to_regclass(schema_prefix || 'referral_deposit_snapshots') IS NULL
     OR to_regclass(schema_prefix || 'referral_awards') IS NULL
     OR to_regclass(schema_prefix || 'referral_audit') IS NULL
     OR to_regclass(schema_prefix || 'deposit_referral_commissions') IS NULL THEN
    RAISE EXCEPTION 'Required referral tables are missing; apply the reviewed referral schema first';
  END IF;
  schema_marker := obj_description(to_regclass(schema_prefix || 'referral_level_sets'), 'pg_class');
  IF schema_marker IS DISTINCT FROM 'hopesscale:referral-sets:v1'
     AND schema_marker IS DISTINCT FROM 'hopesscale:referral-sets:v2-cross-workspace' THEN
    RAISE EXCEPTION 'Unrecognized referral-set schema marker; manual review required';
  END IF;
END $$;

ALTER TABLE referral_memberships
  ADD COLUMN IF NOT EXISTS member_tenant_id uuid;
UPDATE referral_memberships m
SET member_tenant_id = u.tenant_id
FROM users u
WHERE u.id = m.user_id AND m.member_tenant_id IS NULL;
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM referral_memberships m LEFT JOIN users u ON u.id=m.user_id
             WHERE m.member_tenant_id IS NULL OR u.id IS NULL OR m.member_tenant_id<>u.tenant_id) THEN
    RAISE EXCEPTION 'Referral membership member tenancy is inconsistent; manual review required';
  END IF;
END $$;
ALTER TABLE referral_memberships ALTER COLUMN member_tenant_id SET NOT NULL;

ALTER TABLE referral_awards
  ADD COLUMN IF NOT EXISTS beneficiary_tenant_id uuid,
  ADD COLUMN IF NOT EXISTS level_set_tenant_id uuid;
ALTER TABLE deposit_referral_commissions
  ADD COLUMN IF NOT EXISTS beneficiary_tenant_id uuid;

-- Remove only the former same-workspace constraints. All identity FKs are
-- restored below, and the new tenant-pair FKs enforce new cross-workspace rows.
ALTER TABLE referral_memberships DROP CONSTRAINT IF EXISTS fk_ref_member_user_tenant;
ALTER TABLE referral_level_sets DROP CONSTRAINT IF EXISTS fk_ref_set_reviewer_tenant;
ALTER TABLE referral_level_sets DROP CONSTRAINT IF EXISTS fk_ref_set_reviewer;
ALTER TABLE referral_deposit_snapshots DROP CONSTRAINT IF EXISTS fk_ref_snapshot_reviewer_tenant;
ALTER TABLE referral_deposit_snapshots DROP CONSTRAINT IF EXISTS fk_ref_snapshot_reviewer;
ALTER TABLE referral_awards
  DROP CONSTRAINT IF EXISTS fk_ref_award_beneficiary_tenant,
  DROP CONSTRAINT IF EXISTS fk_ref_award_set_tenant,
  DROP CONSTRAINT IF EXISTS fk_ref_award_transaction_tenant,
  DROP CONSTRAINT IF EXISTS fk_ref_award_beneficiary,
  DROP CONSTRAINT IF EXISTS fk_ref_award_set,
  DROP CONSTRAINT IF EXISTS fk_ref_award_transaction;
ALTER TABLE deposit_referral_commissions
  DROP CONSTRAINT IF EXISTS fk_deposit_referral_commissions_tenant_id_tenants,
  DROP CONSTRAINT IF EXISTS fk_deposit_commission_source_tenant,
  DROP CONSTRAINT IF EXISTS fk_deposit_commission_source_user_tenant,
  DROP CONSTRAINT IF EXISTS fk_deposit_commission_beneficiary_tenant,
  DROP CONSTRAINT IF EXISTS fk_deposit_commission_transaction_tenant,
  DROP CONSTRAINT IF EXISTS fk_deposit_commission_beneficiary,
  DROP CONSTRAINT IF EXISTS fk_deposit_commission_transaction,
  DROP CONSTRAINT IF EXISTS fk_deposit_referral_commissions_beneficiary_id_users,
  DROP CONSTRAINT IF EXISTS fk_deposit_referral_commissions_transaction_id_transactions;

-- Preserve direct identity integrity for old rows, whose new tenant metadata is
-- intentionally NULL. New writes populate both tenant columns and are checked
-- against the beneficiary's real wallet tenant and the attributed set tenant.
ALTER TABLE referral_memberships
  ADD CONSTRAINT fk_ref_member_user_tenant FOREIGN KEY(user_id,member_tenant_id)
    REFERENCES users(id,tenant_id) ON DELETE RESTRICT;
ALTER TABLE referral_level_sets
  ADD CONSTRAINT fk_ref_set_reviewer FOREIGN KEY(reviewed_by_id)
    REFERENCES users(id) ON DELETE RESTRICT;
ALTER TABLE referral_deposit_snapshots
  ADD CONSTRAINT fk_ref_snapshot_reviewer FOREIGN KEY(reviewed_by_id)
    REFERENCES users(id) ON DELETE RESTRICT;
ALTER TABLE referral_awards
  ADD CONSTRAINT fk_ref_award_beneficiary FOREIGN KEY(beneficiary_id)
    REFERENCES users(id) ON DELETE RESTRICT,
  ADD CONSTRAINT fk_ref_award_beneficiary_tenant FOREIGN KEY(beneficiary_id,beneficiary_tenant_id)
    REFERENCES users(id,tenant_id) ON DELETE RESTRICT,
  ADD CONSTRAINT fk_ref_award_set FOREIGN KEY(level_set_id)
    REFERENCES referral_level_sets(id) ON DELETE RESTRICT,
  ADD CONSTRAINT fk_ref_award_set_tenant FOREIGN KEY(level_set_id,level_set_tenant_id)
    REFERENCES referral_level_sets(id,tenant_id) ON DELETE RESTRICT,
  ADD CONSTRAINT fk_ref_award_transaction FOREIGN KEY(transaction_id)
    REFERENCES transactions(id) ON DELETE RESTRICT,
  ADD CONSTRAINT fk_ref_award_transaction_tenant FOREIGN KEY(transaction_id,beneficiary_tenant_id)
    REFERENCES transactions(id,tenant_id) ON DELETE RESTRICT;
ALTER TABLE deposit_referral_commissions
  ADD CONSTRAINT fk_deposit_referral_commissions_tenant_id_tenants FOREIGN KEY(tenant_id)
    REFERENCES tenants(id) ON DELETE RESTRICT,
  ADD CONSTRAINT fk_deposit_commission_source_tenant FOREIGN KEY(deposit_id,tenant_id)
    REFERENCES transactions(id,tenant_id) ON DELETE RESTRICT,
  ADD CONSTRAINT fk_deposit_commission_source_user_tenant FOREIGN KEY(source_user_id,tenant_id)
    REFERENCES users(id,tenant_id) ON DELETE RESTRICT,
  ADD CONSTRAINT fk_deposit_commission_beneficiary FOREIGN KEY(beneficiary_id)
    REFERENCES users(id) ON DELETE RESTRICT,
  ADD CONSTRAINT fk_deposit_commission_beneficiary_tenant FOREIGN KEY(beneficiary_id,beneficiary_tenant_id)
    REFERENCES users(id,tenant_id) ON DELETE RESTRICT,
  ADD CONSTRAINT fk_deposit_commission_transaction FOREIGN KEY(transaction_id)
    REFERENCES transactions(id) ON DELETE RESTRICT,
  ADD CONSTRAINT fk_deposit_commission_transaction_tenant FOREIGN KEY(transaction_id,beneficiary_tenant_id)
    REFERENCES transactions(id,tenant_id) ON DELETE RESTRICT;

CREATE INDEX IF NOT EXISTS ix_ref_membership_member_tenant ON referral_memberships(member_tenant_id);
CREATE INDEX IF NOT EXISTS ix_ref_award_beneficiary_tenant ON referral_awards(beneficiary_tenant_id);
CREATE INDEX IF NOT EXISTS ix_ref_award_set_tenant ON referral_awards(level_set_tenant_id);
CREATE INDEX IF NOT EXISTS ix_deposit_commission_beneficiary_tenant
  ON deposit_referral_commissions(beneficiary_tenant_id);
CREATE INDEX IF NOT EXISTS ix_deposit_commissions_tenant_beneficiary
  ON deposit_referral_commissions(tenant_id,beneficiary_id);
CREATE INDEX IF NOT EXISTS ix_deposit_commissions_tenant_source
  ON deposit_referral_commissions(tenant_id,source_user_id);
CREATE INDEX IF NOT EXISTS ix_deposit_referral_commissions_tenant_id
  ON deposit_referral_commissions(tenant_id);

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM referral_memberships m JOIN referral_level_sets s ON s.id=m.level_set_id
             WHERE m.tenant_id<>s.tenant_id) THEN
    RAISE EXCEPTION 'Referral membership points across set-workspace boundary';
  END IF;
  IF EXISTS (SELECT 1 FROM referral_awards a
             WHERE (a.beneficiary_tenant_id IS NOT NULL AND NOT EXISTS
                    (SELECT 1 FROM users u WHERE u.id=a.beneficiary_id AND u.tenant_id=a.beneficiary_tenant_id))
                OR (a.level_set_tenant_id IS NOT NULL AND NOT EXISTS
                    (SELECT 1 FROM referral_level_sets s WHERE s.id=a.level_set_id AND s.tenant_id=a.level_set_tenant_id))) THEN
    RAISE EXCEPTION 'Referral award tenant metadata is inconsistent';
  END IF;
  IF EXISTS (SELECT 1 FROM deposit_referral_commissions c
             WHERE c.beneficiary_tenant_id IS NOT NULL AND NOT EXISTS
                   (SELECT 1 FROM users u WHERE u.id=c.beneficiary_id AND u.tenant_id=c.beneficiary_tenant_id)) THEN
    RAISE EXCEPTION 'Referral commission beneficiary tenant is inconsistent';
  END IF;
END $$;

COMMENT ON TABLE referral_level_sets IS 'hopesscale:referral-sets:v2-cross-workspace';
COMMENT ON TABLE referral_memberships IS 'hopesscale:referral-memberships:v2-cross-workspace';
COMMIT;
