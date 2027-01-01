# Step 69A migration order and rollback controls

## PostgreSQL migration order

Pause application writes and apply each script as an individually reviewed transaction:

1. `docs/sql/email_otp.sql` (member OTP columns and challenge table).
2. `docs/sql/profile_change_requests.sql`.
3. `docs/sql/withdrawal_addresses.sql` (depends on the OTP table).
4. Existing approved Phase B schema files, including `referral_cross_workspace_mapping.sql` before the matching application release.
5. `docs/sql/admin_service_fee_wallet.sql` and `docs/sql/investment_return_settlement.sql` if the target is missing those schemas.
6. `docs/sql/application_role_grants.sql` after all listed tables exist.

The migration role needs DDL privileges on affected tables, schema `USAGE` and `CREATE`, index/constraint creation rights, and `REFERENCES` rights on referenced tables. Validators that use a temporary reference table also need `TEMP`. Review ownership and target role before running any script. The application grants are additive, table-specific, and include no `DELETE`, `TRUNCATE`, or DDL privilege. No `REVOKE` is issued; existing referral audit and award grants remain in place.

## Rollback procedure

The Phase B cross-workspace referral migration adds `referral_memberships.member_tenant_id` and makes it non-null. Reverting Git alone is unsafe: the previous application version inserts membership rows without this required field and may not understand cross-workspace relationships. Do not remove the column, constraints, referral relationships, or financial tables to make an older release start.

If a release rollback is needed, first stop referral-set, registration-attribution, deposit approval, profile/address, and withdrawal writes. Keep the migrated schema in place and roll back only to a specifically reviewed compatibility release that understands `member_tenant_id` and the new OTP/profile/address tables. If no such release exists, keep the application in maintenance/read-only mode until a compatible release is ready. Resume writes only after schema and application compatibility checks pass.

Do not restore a pre-migration backup over a database that has accepted post-migration financial writes. That would discard later transactions, balances, deposits, commissions, and audit records. A backup restore is an explicitly approved disaster-recovery action after stopping writes and reconciling every later record; it is not the normal code rollback. Prefer a forward repair migration that preserves all rows.
