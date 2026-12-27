# Withdrawal stages and database rollout

Spot and scheduled withdrawals use the existing transactions table. New rows
record the stage in `details.withdrawal_bucket` and store gross, net and fee
amounts in cents. The request token is stored in the existing unique
`(tenant_id, idempotency_key)` constraint. No stage-specific schema change
or historical data rewrite is required.

Spot bonuses unlock 24 hours after the associated deposit is approved.
Scheduled withdrawals combine settled investment returns and referral commissions
and require a $15 gross minimum on the 10th or 25th UTC. The 2% fee is
deducted from the request and credited to the admin fee wallet upon approval.

Older withdrawals without a recognized stage retain their stored amounts.
Pending or completed unclassified withdrawals require manual reconciliation.
New withdrawals are held for the affected member until the stage is verified.
Rejected unclassified withdrawals do not consume eligibility or trigger a hold.
Spot eligibility requires a linked, verified, completed deposit with an approval
timestamp. Missing evidence leaves the bonus unavailable for withdrawal.

The admin fee wallet requires the new tables described in
`docs/sql/admin_service_fee_wallet.sql`. The PostgreSQL SQL is a proposal
for prior review and explicit approval. It has not been applied by this work.
Existing fee history is not backfilled. Apply approved schema changes before
running this version against an existing database. SQLite installations
need an equivalent reviewed schema update.
