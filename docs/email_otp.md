# Email OTP authentication

Registration requires an international mobile number (stored in normalized E.164 form) and a one-use email code. Mobile numbers are not verified by SMS. Every password login, including owner and administrator logins, requires a fresh email code. Existing users may continue to log in without a mobile number.

Codes are six digits, expire after ten minutes, allow five attempts, and have a 60-second resend cooldown. Only an HMAC digest is stored in the database. A successfully verified login or registration consumes the challenge and creates a new authenticated session. Sessions created before OTP was enabled are rejected because they do not have the OTP verification marker.

Each withdrawal requires a fresh email OTP bound to the member, tenant, withdrawal type, gross amount, fee, net amount, request token, and currently approved destination/network. Address registration/change and payout confirmation use separate context kinds. The OTP is consumed in the same transaction that reserves the withdrawal; failed eligibility or accounting checks roll that consumption back. No withdrawal record or reservation is created before confirmation.

## Local SQLite migration

The guarded command only accepts the configured development database at `instance/hopesscale.db`. It creates a timestamped SQLite backup first and adds nullable `users.mobile_number` and `users.email_verified_at` columns plus `email_otp_challenges` and its indexes. It does not seed or delete data. Stop if the target path or an existing OTP schema fails validation.

```powershell
.\.venv\Scripts\python.exe -m flask --app run.py migrate-email-otp --confirm MIGRATE
.\.venv\Scripts\python.exe run.py
```

SMTP values are read from the existing `.env`; the defaults are Hostinger SMTP on port 465 with SSL and sender `noreply@hopesscale.com`. Keep credentials in `.env` and out of Git. The password-reset endpoints and token flow are unchanged.

## Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

For PostgreSQL migration ordering, grants, and a safe application rollback around `member_tenant_id`, see `docs/step69a_rollback.md`.
