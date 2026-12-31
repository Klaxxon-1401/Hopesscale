# Referral level sets

## Account and network model

Each member keeps one login, one identity, and one shared wallet. Registration creates an approved initial referral set and its code. A member can request additional sets at any time. An administrator must approve an additional set before its code can accept registrations. Set owners do not receive a second identity or wallet.

`ReferralMembership` stores a member's single incoming referral position. Its unique user constraint prevents membership in multiple sets. A member may own any number of sets and may also have one incoming membership. The owner is outside the member list shown for their own set. A referral code registers the new member under the code owner's set.

Additional sets form parallel branches. Each code determines the direct membership edge and the independent referral chain for that branch. Existing members remain in their original set if a set is suspended. Suspension stops new registrations through that code, while existing members retain commission eligibility. Parent corrections change future deposit attribution only.

## Commission processing

The qualifying event is a completed, verified deposit. Phase 1 creates the investment from that deposit but does not create another commission event. A deposit snapshot records the eligible upline recipients and set positions when the deposit request is made. Deposit approval uses that saved attribution, so later parent corrections do not change a pending deposit's recipients.

The application uses the existing beneficiary-tier rate table. Its standard rates are 3%, 1%, 0.50%, 0.25%, and 0.25%. Processing considers at most five eligible uplines in the deposit's referral chain. A recipient is planned once per event. A canonical ledger idempotency key and unique database constraints protect retries and concurrent calls. The wallet ledger credit, commission rows, award rows, and deposit approval share one transaction.

Commissions use each beneficiary's existing shared wallet and the existing referral transaction kind. They continue to be included in scheduled-withdrawal eligibility by the current wallet service. Referral sets do not create wallets or alter withdrawal rules.

## Administrator controls

Administrators can approve or reject pending additional-set requests, suspend or resume approved sets, correct a membership's parent prospectively, and review ambiguous pending-deposit attribution. Set decisions and parent corrections create audit records. A pending deposit with unresolved attribution is held until an administrator confirms the displayed current chain. The review operation checks a digest of that chain so a change during review requires another review.

## Migration and deployment

The PostgreSQL migration is [`docs/sql/referral_level_sets.sql`](/D:/Hopesscale_Project/Hopesscale/docs/sql/referral_level_sets.sql). It adds the set, membership, deposit-snapshot, award, and audit tables with tenant-scoped foreign keys, global membership uniqueness, and award idempotency constraints. It creates an initial set for each existing user using the existing referral code and copies each existing referral edge into a membership. It does not rewrite wallet balances, ledger transactions, or existing commission rows.

For the approved local SQLite development database only, `flask --app run.py migrate-referral-sets-sqlite --confirm MIGRATE` performs the additive table creation and the same initial-code/edge copy. It takes a timestamped backup first, validates legacy codes and referral integrity, and marks pending deposits for manual attribution review without changing their transactions. It refuses other database targets and partial referral schemas. This command is not a production migration; production remains on the reviewed PostgreSQL SQL migration above.

Existing pending deposits receive a `review` snapshot because their original set attribution is not reliably recorded. Their old commission rows are retained. The application checks existing commission history and holds inconsistent historical evidence for manual review rather than paying it again. The migration does not backfill awards for historical commissions.

The script runs in one transaction and rejects an unmarked partial referral schema, invalid legacy codes, cross-tenant or self-referrals, code mismatches, and cycles. Run it only after a reviewed backup and a maintenance plan, against a schema matching the current PostgreSQL 18 application models. Verify the complete migration on an isolated copy first. The script has not been run against production.

For a production rollout, pause deposit submissions and approvals, take the reviewed backup, apply this schema migration, deploy the matching application release, and verify registration, set approval, and deposit approval before resuming deposits. This avoids a period where the old application can approve a pending deposit without using its new attribution snapshot. Keep the prior release available until smoke checks pass. If deployment must be reversed, stop referral writes and restore the reviewed database backup or use a separately reviewed forward migration. Do not remove these tables or inferred historical data through an automatic down migration.

## Local verification

SQLite tests use isolated in-memory databases. PostgreSQL referral tests use the guarded local Phase 2G database, add only the referral test schema when the explicit referral-schema option is supplied, and create synthetic records. The migration rehearsal runs the SQL twice inside a transaction-scoped temporary schema and always rolls the schema back. A separate regression rejects an unmarked partial schema and verifies rollback.

The local tests do not establish production compatibility. Production schema and legacy data still require a reviewed backup, preflight, and migration window.
