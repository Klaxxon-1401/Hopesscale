-- Permanent member withdrawal destination and OTP-verified admin change history.
-- Additive only: historical transactions and their details JSON are untouched.
BEGIN;

CREATE TABLE IF NOT EXISTS withdrawal_addresses (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL,
    user_id uuid NOT NULL UNIQUE,
    network varchar(16) NOT NULL,
    address varchar(128) NOT NULL,
    status varchar(16) NOT NULL DEFAULT 'active',
    verified_at timestamptz NOT NULL,
    verification_challenge_id uuid NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_withdrawal_address_user_tenant
      FOREIGN KEY (user_id, tenant_id) REFERENCES users (id, tenant_id) ON DELETE RESTRICT,
    CONSTRAINT fk_withdrawal_address_otp
      FOREIGN KEY (verification_challenge_id) REFERENCES email_otp_challenges (id) ON DELETE RESTRICT,
    CONSTRAINT ck_withdrawal_addresses_withdrawal_address_network CHECK (network IN ('bsc', 'tron')),
    CONSTRAINT ck_withdrawal_addresses_withdrawal_address_status CHECK (status = 'active'),
    CONSTRAINT ck_withdrawal_addresses_withdrawal_address_length CHECK (length(address) BETWEEN 20 AND 128)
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
    otp_challenge_id uuid NOT NULL UNIQUE,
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
    CONSTRAINT ck_withdrawal_address_change_requests_withdrawal_address_change_network
      CHECK (current_network IN ('bsc', 'tron') AND proposed_network IN ('bsc', 'tron')),
    CONSTRAINT ck_withdrawal_address_change_requests_withdrawal_address_change_status
      CHECK (status IN ('pending', 'approved', 'rejected')),
    CONSTRAINT ck_withdrawal_address_change_requests_withdrawal_address_change_current_length
      CHECK (length(current_address) BETWEEN 20 AND 128),
    CONSTRAINT ck_withdrawal_address_change_requests_withdrawal_address_change_length
      CHECK (length(proposed_address) BETWEEN 20 AND 128),
    CONSTRAINT ck_withdrawal_address_change_requests_withdrawal_address_change_decision_state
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

COMMIT;
