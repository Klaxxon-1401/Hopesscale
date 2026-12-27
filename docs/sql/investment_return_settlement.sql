-- Proposed additive PostgreSQL migration. Review and authorize separately.
-- Existing investments remain in review. No historical ledger rows are changed.
ALTER TABLE investments ADD COLUMN return_policy_version VARCHAR(32);
ALTER TABLE investments ADD COLUMN return_reconciliation_state VARCHAR(16) NOT NULL DEFAULT 'review';
ALTER TABLE investments ADD COLUMN return_reconciliation_reference VARCHAR(160);
ALTER TABLE investments ADD COLUMN accrued_periods INTEGER NOT NULL DEFAULT 0;

CREATE TABLE investment_return_settlements (
    id UUID PRIMARY KEY,
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE RESTRICT,
    investment_id UUID NOT NULL REFERENCES investments(id) ON DELETE RESTRICT,
    settlement_date DATE NOT NULL,
    cutoff_at TIMESTAMPTZ NOT NULL,
    amount_cents BIGINT NOT NULL CHECK (amount_cents > 0),
    transaction_id UUID NOT NULL UNIQUE REFERENCES transactions(id) ON DELETE RESTRICT,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX ix_return_settlement_tenant ON investment_return_settlements(tenant_id);
CREATE INDEX ix_return_settlement_investment ON investment_return_settlements(investment_id);

CREATE TABLE investment_return_accruals (
    id UUID PRIMARY KEY,
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE RESTRICT,
    investment_id UUID NOT NULL REFERENCES investments(id) ON DELETE RESTRICT,
    period_index INTEGER NOT NULL CHECK (period_index > 0),
    period_started_at TIMESTAMPTZ NOT NULL,
    period_ended_at TIMESTAMPTZ NOT NULL CHECK (period_ended_at > period_started_at),
    amount_cents BIGINT NOT NULL CHECK (amount_cents >= 0),
    calculation_version VARCHAR(32) NOT NULL,
    settlement_id UUID REFERENCES investment_return_settlements(id) ON DELETE RESTRICT,
    historical_transaction_id UUID REFERENCES transactions(id) ON DELETE RESTRICT,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    UNIQUE (investment_id, period_index),
    CHECK (settlement_id IS NULL OR historical_transaction_id IS NULL)
);
CREATE INDEX ix_return_accrual_tenant ON investment_return_accruals(tenant_id);
CREATE INDEX ix_return_accrual_investment ON investment_return_accruals(investment_id);
CREATE INDEX ix_return_accrual_settlement ON investment_return_accruals(settlement_id);
