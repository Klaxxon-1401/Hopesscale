-- Proposed PostgreSQL schema. Review and explicitly approve before applying.
-- Creates new tables only. No historical balances are changed.

CREATE TABLE admin_fee_wallets (
	tenant_id UUID NOT NULL,
	balance_cents BIGINT NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
	CONSTRAINT pk_admin_fee_wallets PRIMARY KEY (tenant_id),
	CONSTRAINT ck_admin_fee_wallets_admin_fee_wallet_nonnegative CHECK (balance_cents >= 0),
	CONSTRAINT fk_admin_fee_wallets_tenant_id_tenants FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE RESTRICT
);

CREATE TABLE admin_fee_credits (
	tenant_id UUID NOT NULL,
	withdrawal_id UUID NOT NULL,
	amount_cents BIGINT NOT NULL,
	id UUID NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
	CONSTRAINT pk_admin_fee_credits PRIMARY KEY (id),
	CONSTRAINT ck_admin_fee_credits_admin_fee_credit_positive CHECK (amount_cents > 0),
	CONSTRAINT fk_admin_fee_credits_tenant_id_admin_fee_wallets FOREIGN KEY(tenant_id) REFERENCES admin_fee_wallets (tenant_id) ON DELETE RESTRICT,
	CONSTRAINT uq_admin_fee_credits_withdrawal_id UNIQUE (withdrawal_id),
	CONSTRAINT fk_admin_fee_credits_withdrawal_id_transactions FOREIGN KEY(withdrawal_id) REFERENCES transactions (id) ON DELETE RESTRICT
);

CREATE INDEX ix_admin_fee_credits_tenant_id ON admin_fee_credits (tenant_id);
