# Member profile change requests

Members can request changes to their name, email/login address, and mobile number from **Profile settings**. A submitted request stores the current values and the complete proposed profile snapshot. The live `users` row remains unchanged while the request is pending.

An active platform administrator reviews the request and approves or rejects it as one unit. The request and member remain tenant-bound; the reviewer follows the application's platform-wide administrator authorization. Approval applies the proposed fields to the existing user row. Rejection preserves the current profile. Each request remains in the request history with its reviewer, decision time, and optional note. Only one request per member can be pending at a time.

Changing the email clears `users.email_verified_at`; the regular login flow continues to send its required OTP to the newly approved email. Password change and password reset remain separate flows and are not included in profile requests.

## Schema installation

The additive PostgreSQL schema is in `docs/sql/profile_change_requests.sql`. Review and run it as a transaction in the intended database. It creates one request table and its indexes; it does not alter member, wallet, investment, referral, or transaction records. Do not add the user mobile unique index as part of this migration: the active local database has a known duplicate canonical mobile value and requires separate resolution and authorization.

For local SQLite testing, the model is included in SQLAlchemy metadata and is created by the isolated test fixture. No local persistent database migration is performed by the tests.
