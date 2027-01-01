# Referral level sets

## Account and network model

Each member keeps one login, one identity, and one shared wallet. Registration creates an approved initial referral set and its code. A member can request additional sets at any time. An administrator must approve an additional set before its code can accept registrations. Set owners do not receive a second identity or wallet.

`ReferralMembership` stores a member's single incoming referral position. Its unique user constraint prevents membership in multiple sets. A member may own any number of sets and may also have one incoming membership. `tenant_id` identifies the referral set's workspace; `member_tenant_id` identifies the referred member's actual workspace. Mapping never changes a member's `users.tenant_id`, wallet, or financial records. The owner is outside the member list shown for their own set. A referral code registers the new member under the code owner's set.

Additional sets form parallel branches. Each code determines the direct membership edge and the independent referral chain for that branch. Existing members remain in their original set if a set is suspended. Suspension stops new registrations through that code, while existing members retain commission eligibility. Parent corrections change future deposit attribution only.

## Commission processing

The qualifying event is a completed, verified deposit. Phase 1 creates the investment from that deposit but does not create another commission event. A deposit snapshot records the eligible upline recipients and set positions when the deposit request is made. Deposit approval uses that saved attribution, so later parent corrections do not change a pending deposit's recipients.

The application uses the existing beneficiary-tier rate table. Its standard rates are 3%, 1%, 0.50%, 0.25%, and 0.25%. Processing considers at most five eligible uplines in the deposit's referral chain. A recipient is planned once per event. A canonical ledger idempotency key and unique database constraints protect retries and concurrent calls. The wallet ledger credit, commission rows, award rows, and deposit approval share one transaction.

Commissions use each beneficiary's existing shared wallet in the beneficiary's actual workspace and the existing referral transaction kind. The source deposit and commission row retain the depositor's workspace; award metadata separately records the beneficiary-wallet and referral-set workspaces. They continue to be included in scheduled-withdrawal eligibility by the current wallet service. Referral sets do not create wallets or alter withdrawal rules.

## Administrator controls

Administrators can approve or reject pending additional-set requests, suspend or resume approved sets, correct a membership's parent prospectively, and review ambiguous pending-deposit attribution. Set decisions and parent corrections create audit records. A pending deposit with unresolved attribution is held until an administrator confirms the displayed current chain. The review operation checks a digest of that chain so a change during review requires another review.

## Migration and deployment

The first PostgreSQL migration is [`docs/sql/referral_level_sets.sql`](/D:/Hopesscale_Project/Hopesscale/docs/sql/referral_level_sets.sql). The Phase B cross-workspace extension is [`docs/sql/referral_cross_workspace_mapping.sql`](/D:/Hopesscale_Project/Hopesscale/docs/sql/referral_cross_workspace_mapping.sql). Apply both in order, each in its own reviewed PostgreSQL transaction. The extension adds member, beneficiary, and set workspace metadata and replaces same-workspace referral foreign keys with identity foreign keys plus tenant-pair checks for new rows. Legacy commission tenant metadata stays NULL when it was not recorded; balances, ledger rows, attribution snapshots, commission amounts, and award history are not rewritten.

For a local SQLite development database, `flask --app run.py migrate-referral-sets-sqlite --confirm MIGRATE` creates the initial Phase 2 schema. After that, `flask --app run.py migrate-referral-cross-workspace-sqlite --confirm MIGRATE` takes a timestamped backup and atomically rebuilds only referral metadata tables to match the current models. It copies existing amounts and history unchanged, derives the required member workspace from the referenced user, leaves missing historical commission attribution metadata NULL, and runs `PRAGMA foreign_key_check` before commit. Both commands are guarded to the exact local development database path. Neither command was run as part of this implementation.

Existing pending deposits receive a `review` snapshot because their original set attribution is not reliably recorded. Their old commission rows are retained. The application checks existing commission history and holds inconsistent historical evidence for manual review rather than paying it again. The migration does not backfill awards for historical commissions.

The first PostgreSQL script runs in one transaction and rejects an unmarked partial referral schema, invalid legacy codes, cross-tenant or self-referrals, code mismatches, and cycles. The Phase B script is repeatable and transactional; it rejects missing tables or inconsistent member/award tenant metadata. Review and rehearse both against an isolated PostgreSQL 18 copy before any production use. No production connection or migration was used here.

For a production rollout, pause deposit submissions and approvals, take the reviewed backup, apply this schema migration, deploy the matching application release, and verify registration, set approval, and deposit approval before resuming deposits. This avoids a period where the old application can approve a pending deposit without using its new attribution snapshot. Keep the prior release available until smoke checks pass. If deployment must be reversed, stop referral writes and restore the reviewed database backup or use a separately reviewed forward migration. Do not remove these tables or inferred historical data through an automatic down migration.

## Local verification

SQLite tests use isolated in-memory databases. PostgreSQL referral tests use the guarded local Phase 2G database, add only the referral test schema when the explicit referral-schema option is supplied, and create synthetic records. The migration rehearsal runs the SQL twice inside a transaction-scoped temporary schema and always rolls the schema back. A separate regression rejects an unmarked partial schema and verifies rollback.

The local tests do not establish production compatibility. Production schema and legacy data still require a reviewed backup, preflight, and migration window.
