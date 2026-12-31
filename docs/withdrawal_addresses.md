# Permanent withdrawal address

Each member has one active withdrawal destination, stored as a network/address pair. Initial registration is validated and activated only after a one-use email OTP. A later proposed pair is OTP-verified before a pending change request is created. The current pair remains active until a platform administrator approves the request.

Address-change requests preserve the old pair, proposed pair, OTP challenge reference, decision, administrator, timestamp, and rejection reason. Rejections require a reason. Requests and address ownership are scoped to the member and tenant. Existing withdrawal transactions keep their original network and address snapshots in `transactions.details`; this feature does not rewrite them.

Both spot and scheduled withdrawal service calls load and lock the active destination from `withdrawal_addresses`. The browser does not submit a network or destination with a withdrawal request. Requests fail when no active verified destination exists.

The SQLite-only additive migration is `flask migrate-withdrawal-addresses --confirm MIGRATE`. It is restricted to the configured local `instance/hopesscale.db`, creates a timestamped SQLite backup, rejects partial/incompatible schemas, and creates only the two address tables and their indexes. PostgreSQL schema is documented in `docs/sql/withdrawal_addresses.sql`; it has not been applied to production.
