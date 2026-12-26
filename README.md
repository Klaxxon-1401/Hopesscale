# Hopesscale

A full-stack **educational fintech prototype**: a dark, editorial investment
workspace with wallet funding, monthly return amounts credited daily, and a five-level
referral commission engine. The application is intentionally complete enough to
demonstrate real product mechanics while refusing to pretend that it handles
real money.

> **Prototype only.** No real deposits, payouts, securities, or investment
> advice are involved. All people, balances, rates, and returns are fictional.
> Do not deploy this as a financial product without legal, compliance,
> licensing, and provider due diligence.

---

## What is included

- Public landing page, signup, login, and a responsive authenticated workspace.
- Multi-tenant data isolation by workspace.
- Wallet deposit and withdrawal workflows with pending, completed, rejected,
  and refund states.
- One account plan with a minimum deposit of $500, a 5% one-time
  deposit bonus, and a 12.381% monthly return calculated on the
  actual verified principal. Each monthly amount is divided by the actual
  number of calendar days (28/29/30/31) and credited daily after each
  completed 24-hour period from deposit approval for 15 months. There is
  no half-month lump-sum return. Five-level referral commissions are paid
  when deposits are verified.
- Every user has a short member/referral ID and can own any number of accounts.
  Each verified deposit opens one account with its own unique short account ID,
  tier snapshot,
  amount and daily return schedule. Affiliate credits from that deposit go to
  the referrer's wallet.
- Daily returns are separate ledger credits, posted only after each completed
  24-hour period. Withdrawal requests are accepted only on the 10th and 25th;
  members may request available wallet earnings (bonus, daily returns and
  referral commissions), less the 1% fee. Invested deposit principal is not
  withdrawable. Pending withdrawals reserve the requested net amount plus fee.
- A scheduler entry point that catches up due daily credits idempotently. A
  systemd service/timer example runs it every five minutes so an eligible daily
  credit is posted shortly after its exact 24-hour due time even when a member
  is not browsing the site.
- Immutable transaction ledger, referral commission audit table, and activity
  filters with pagination.
- Security baseline: scrypt password hashing, signed HTTP-only sessions, CSRF,
  CSP, security headers, rate limits, strict validation, and tenant-scoped
  queries.
- A seeded demo workspace with a working referral chain, historical positions,
  returns, and pending wallet requests.
- Dependency-free server-rendered charts and visual design; no CDN or external
  font requests.
- A pytest suite covering auth, wallet invariants, returns, referrals,
  cross-tenant access, configuration, and utilities.

## Demo

After seeding, sign in with:

| Account | Role | Email | Password |
| --- | --- | --- | --- |
| Alex Morgan | Workspace owner | `alex@hopesscale.test` | `HopesscaleDemo!2026` |
| Maya Chen | Investor · direct invite | `maya@hopesscale.test` | `HopesscaleDemo!2026` |
| Jonas Reed | Investor · direct invite to Maya | `jonas@hopesscale.test` | `HopesscaleDemo!2026` |
| Priya Shah | Investor · second level from Maya | `priya@hopesscale.test` | `HopesscaleDemo!2026` |
| Leo Park | Investor · Level 3 from Maya | `leo@hopesscale.test` | `HopesscaleDemo!2026` |
| Noor Haddad | Investor · Level 4 from Maya | `noor@hopesscale.test` | `HopesscaleDemo!2026` |
| Elena Rossi | Investor · Level 5 from Maya | `elena@hopesscale.test` | `HopesscaleDemo!2026` |

The administrator account is **admin@hopesscale.com**. Its password is private and is
set locally with `flask --app run.py set-admin-password`; it is never shared with demo members.
The seven fictional member accounts below use the local-only `DEMO_MEMBER_PASSWORD`
(default: `HopesscaleDemo!2026`). The seeded workspace is **Hopesscale** (`hopesscale`).
The referral chain is:

```
Alex → Maya → Jonas → Priya → Leo → Noor → Elena
```

This chain lets Alex and Maya each see five referral levels. Run
`flask --app run.py reset-demo-members` to replace the seeded customer accounts
and their activity while preserving the administrator account. The demo password comes from `DEMO_MEMBER_PASSWORD` and can be
overridden before seeding.

### Hopesscale plan

Each verified deposit of at least $500 opens one account. A 5% one-time
deposit bonus is credited to the member's wallet.

The monthly return reference is calculated at 12.381% of the actual verified
principal. Each calendar month's amount is divided by that calendar month's
actual number of days (28/29/30/31). A daily credit is posted only after each
completed 24-hour period from the deposit approval timestamp. The 5% spot
bonus is credited immediately on approval; no half-month amount is paid as a
lump sum. The 15-month account term is measured from the approval timestamp.

Withdrawals are a separate process: members may submit a request only on the
10th or 25th (UTC). They may request any amount up to their spendable wallet
earnings (bonus, daily returns, referral commissions and other credited
earnings), less the 1% fee. The invested deposit principal is excluded. The
existing minimum withdrawal amount remains $25 unless changed in configuration.

Verified deposits also trigger five-level referral commissions:

| Referral level | Commission |
| --- | ---: |
| Level 1 | 3% |
| Level 2 | 1% |
| Level 3 | 0.5% |
| Level 4 | 0.25% |
| Level 5 | 0.25% |

The account's internal database ID links the deposit, schedule, admin
record and user notification. Previously funded accounts retain their
recorded amounts, terms and schedules.

### Deposit receiving addresses

Set `DEPOSIT_ADDRESS_BSC` and `DEPOSIT_ADDRESS_TRON` to the public receiving
addresses for your USDT wallets. The deposit form displays the saved address
for the selected network and disables submissions on networks with no valid
address. An administrator verifies the external transfer before crediting it.
Use a private administrator credential and disable demo mode on a deployment
that displays actual receiving addresses.

## Quick start

Requirements: Python **3.11+**, pip, and a terminal. SQLite is embedded, so no
database server is needed for local development.

```bash
cd hopesscale

python -m venv .venv
source .venv/bin/activate          # bash/zsh
# fish: source .venv/bin/activate.fish
# Windows: .venv\Scripts\activate

python -m pip install --upgrade pip
python -m pip install -r requirements-dev.txt

cp .env.example .env                # optional; defaults work out of the box

flask --app run.py init-db --seed
flask --app run.py set-admin-password
flask --app run.py run --debug
```

Open <http://127.0.0.1:5000>.

## Deploy on Render

The repository includes a `render.yaml` Blueprint for the Flask site and
PostgreSQL database. The Blueprint initializes the schema and starts Gunicorn
with automatic demo seeding disabled. For an existing service, keep its
database and configure the two receiving addresses in its environment. Rotate
any previously shared admin password before enabling deposits.

Render's free web service sleeps after 15 minutes without traffic, so
the next visit may take about a minute to wake. Its free PostgreSQL database is
temporary and expires after 30 days; export anything you want to keep before
then. See [Render's free instance limits](https://render.com/docs/free).

The local database is `instance/hopesscale.db`. To rebuild the demo from scratch:

```bash
rm -f instance/hopesscale.db
flask --app run.py init-db --seed
flask --app run.py set-admin-password
```

`init-db` uses `db.create_all()` for prototype convenience. Production should
use versioned migrations (see below).

### Useful commands

```bash
# Run the test suite
pytest -q

# Coverage report
pytest --cov=app --cov-report=term-missing

# Seed only (refuses to run in production)
flask --app run.py seed-demo

# Create or repair demo sign-ins on an already-seeded database
flask --app run.py ensure-demo

# Post all daily returns whose exact 24-hour due time has passed
flask --app run.py credit-returns

# Replay a specific date, e.g. for a scheduler backfill
flask --app run.py credit-returns --as-of 2026-11-30
```

## Configuration

Configuration comes from environment variables, optionally loaded from `.env`.
See `.env.example` for the full list.

| Variable | Default | Purpose |
| --- | --- | --- |
| `APP_ENV` | `development` | Selects `development`, `testing`, `demo`, or `production` |
| `SECRET_KEY` | dev placeholder | Session signing key; production requires 32+ characters |
| `DATABASE_URL` | SQLite | SQLAlchemy URI; PostgreSQL in production |
| `DEMO_MODE` | `true` locally, `false` on Render | Enables internal simulation helpers |
| `DEMO_MEMBER_PASSWORD` | `HopesscaleDemo!2026` | Local sample-member password only; never used for the administrator |
| `SESSION_HOURS` | `8` | Absolute session lifetime |
| `SESSION_COOKIE_SECURE` | `false` | Require HTTPS for the session cookie |
| `TRUST_PROXY_HEADERS` | `false` | Honor `X-Forwarded-*` from a trusted proxy |
| `FORCE_HTTPS` | `false` | Redirect insecure requests |
| `RATELIMIT_STORAGE_URI` | `memory://` | Use Redis for multi-process deployments |
| `RATELIMIT_DEFAULT` | `300 per hour` | Global default limit |

Development and testing defaults are intentionally convenient. The production
config **fails closed** at startup unless it has a strong `SECRET_KEY`, a
PostgreSQL `DATABASE_URL`, `DEMO_MODE` disabled, and proxy trust enabled. The
hosted `demo` config also requires a strong key, PostgreSQL, trusted proxy
headers, secure cookies, and HTTPS, while leaving fictional demo workflows on.

## Architecture

```text
hopesscale/
├── app/
│   ├── __init__.py          # app factory, hooks, template globals, errors
│   ├── config.py            # environment configs + production validation
│   ├── constants.py         # plans, rates, networks, labels
│   ├── extensions.py        # SQLAlchemy, CSRF, limiter instances
│   ├── forms.py             # WTForms validation
│   ├── security.py          # sessions, login guard, CSP and headers
│   ├── seed.py              # fictional Hopesscale workspace
│   ├── cli.py               # init-db, seed-demo, ensure-demo, credit-returns
│   ├── models/              # Tenant, User, Wallet, Investment, Transaction, Referral
│   ├── services/            # auth, ledger, wallet, investments, referrals, payments
│   ├── routes/              # public, auth, dashboard, portfolio, wallet, referrals, activity
│   ├── templates/           # Jinja layouts + pages + macros
│   └── static/              # local CSS, JS, fonts, logo
├── docs/architecture.md     # request path, ERD, state machines, integration seams
├── tests/                   # pytest suite and factories
├── run.py                   # local Flask entry point
├── wsgi.py                  # Gunicorn entry point
├── requirements*.txt
└── .env.example
```

### Request and data flow

1. Flask loads the session and re-validates the user, tenant, active status, and
   absolute session age on every request.
2. Routes enforce authentication, CSRF, rate limits, and form validation.
3. Domain services perform wallet and ledger mutations inside a single database
   transaction.
4. Jinja renders server-side HTML. JavaScript is progressive enhancement only;
   every form works without it.

Detailed diagrams and design decisions are in
[`docs/architecture.md`](docs/architecture.md).

### Tenant model

A tenant is a client workspace and the isolation boundary for all financial
data. Self-service signup creates a new tenant and an `owner`. Signup with a
valid referral code joins the inviter's tenant as an `investor` and creates one
referral edge. This keeps each referral tree and its commissions inside a single
ledger.

Every wallet, investment, transaction, referral, and commission row carries a
`tenant_id`. Personal queries filter by both tenant and user. Cross-tenant IDs
return "not found" instead of revealing that a record exists.

## Financial mechanics

### Integer money and basis points

All balances are integer **cents**. Rates are integer **basis points**
(1 bps = 0.01%). The helper in `app/utils.py` performs half-up rounding:

```python
def basis_points(amount_cents: int, rate_bps: int) -> int:
    return (amount_cents * rate_bps + 5_000) // 10_000
```

This avoids floating-point drift in ledgers and commission splits.

### Legacy position plans

New accounts use the Hopesscale plan. The older
plan snapshots remain readable for positions created before the tier update.

| Plan | Minimum | Term | Monthly rate | Annualised display |
| --- | --- | --- | --- | --- |
| Foundation | $100 | 6 months | 0.75% | 9.00% |
| Meridian | $1,000 | 12 months | 1.25% | 15.00% |
| Summit | $5,000 | 24 months | 1.75% | 21.00% |

Monthly return:

```
monthly_return_cents = basis_points(principal_cents, monthly_rate_bps)
```

A legacy $2,500 Meridian position credits **$31.25** per month for 12 months,
then matures. Rates are illustrative; the annualised figure is a simple display
multiple, not a compounding promise.

### Daily return settlement

Each deposit-funded account stores a daily-credit cursor, `next_credit_on`,
and `matures_on`. The first daily return becomes eligible at exactly 24 hours
after the verified deposit approval timestamp. For each earning date, the
monthly return cents are divided by the number of days in that calendar month;
remainder cents are assigned to the earliest days so a complete calendar month
adds up exactly to the configured monthly return. Each daily ledger credit uses
an idempotency key `daily-return:<investment_id>:<earning_date>`, so retries
cannot double-credit a day. Late scheduler runs catch up each missed daily
period individually.

The application also attempts a catch-up when a signed-in user makes a
request. For unattended daily wallet credits, configure the `credit-returns`
CLI command to run periodically (for example every 15 minutes); it posts only
periods whose full 24-hour due time has passed. The default command uses the
current UTC timestamp. The optional `--as-of YYYY-MM-DD` flag is for date-based
backfills and treats that date as a full-day cutoff.

In production, call the CLI from a scheduler:

```cron
# Every hour; the command is idempotent and catches up missed periods.
0 * * * * cd /srv/hopesscale && .venv/bin/flask --app run.py credit-returns >> /var/log/hopesscale-returns.log 2>&1
```

For larger deployments, use Celery beat, Cloud Scheduler, or a queue worker and
call the same service function with a database advisory lock per tenant.

### Referral commissions

Commissions are paid **once per new position**, at opening, on the investor's
principal:

```
commission_cents = basis_points(verified_deposit_cents, level_rate_bps)
```

| Level | Relationship | Rate | $10,000 position |
| --- | --- | --- | --- |
| 1 | Direct referrer | 3% | $300.00 |
| 2 | Their referrer | 1% | $100.00 |
| 3 | Third degree | 0.5% | $50.00 |
| 4 | Fourth degree | 0.25% | $25.00 |
| 5 | Fifth degree | 0.25% | $25.00 |
| | **Total** | **5.00%** | **$500.00** |

For new tier accounts, commissions are based on the referred user's verified
deposit amount and credited when an admin confirms receipt. Older position
plans retain their original position-opening commission behavior.
For new tier accounts, the platform funds commissions when an admin verifies a
deposit; the depositor's balance is not reduced. The service walks `referrals`
edges upward with cycle protection and a hard five-level cap. Each payout has a unique key
`referral:<investment_id>:<level>:<beneficiary_id>` and an immutable
`referral_commissions` row linked to its ledger transaction.

### Wallet lifecycle

- **Deposit:** creates a pending transaction. The balance changes only when a
  reviewer confirms the external transfer. Duplicate transaction hashes supplied to the service are rejected per tenant.
- **Withdrawal:** accepts requests only on the 10th and 25th (UTC), validates
  that the net request plus the 1% fee fits the available earnings wallet,
  reserves that gross amount immediately, and creates a pending transaction.
  Approval marks it sent; rejection writes a separate `withdrawal_refund`
  credit so the statement remains auditable. The principal already allocated
  to an investment is not in available wallet cash and cannot be withdrawn.
- Local seed and test helpers are available with `DEMO_MODE=true`. The browser exposes the admin review flow.

## Security notes

- Passwords use Werkzeug **scrypt** with per-password salts and encoded
  parameters for future upgrades. Minimum length is 12 characters.
- Authentication uses Flask's signed session cookie, not a JWT in
  `localStorage`. Cookies are HTTP-only, SameSite=Lax, and Secure in production.
  Login clears the prior session to prevent fixation; an absolute server-side
  lifetime is enforced on each request.
- **CSRF** tokens protect every mutating form; expired tokens render a dedicated
  recovery page.
- **CSP** is strict: `script-src 'self'`, `style-src 'self'`, no inline scripts,
  styles, or event handlers. Fonts and scripts are served locally.
- Additional headers: frame denial, `nosniff`, referrer policy, permissions
  policy, COOP, and HSTS on HTTPS responses.
- **Rate limits** cover login, signup, deposits, withdrawals and investments. Use Redis in production.
- Inputs are validated by WTForms and re-validated in services (amount limits,
  supported networks, address formats, plan codes, ownership).
- Session identities are re-checked against the database on every request;
  suspended users or tenants are logged out.
- Demo settlement helpers are disabled when `DEMO_MODE` is off.
- Production startup fails if critical settings are unsafe.

### Production deployment sketch

```bash
python -m pip install -r requirements.txt -r requirements-postgres.txt
export APP_ENV=production
export SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
export DATABASE_URL="postgresql://hopesscale:password@db:5432/hopesscale"
export DEMO_MODE=false
export TRUST_PROXY_HEADERS=true
export FORCE_HTTPS=true
export SESSION_COOKIE_SECURE=true
export RATELIMIT_STORAGE_URI="redis://redis:6379/0"

gunicorn --workers 4 --bind 0.0.0.0:8000 wsgi:app
```

Put Gunicorn behind a TLS-terminating proxy that overwrites
`X-Forwarded-Proto`, `X-Forwarded-For`, and `X-Forwarded-Host`. Only then enable
`TRUST_PROXY_HEADERS`. Terminate TLS with a valid certificate; HSTS is emitted
on secure responses.

Before going live:

- Replace `db.create_all()` with **Alembic/Flask-Migrate** migrations and review
  them.
- Move rate-limit storage to Redis and sessions to a shared store if you run
  multiple processes.
- Add structured logging, error tracking, uptime checks, and database backups.
- Add email verification, password reset, MFA, and account recovery.
- Add a real audit log for administrative actions and immutable exportable
  statements.
- Reconcile every completed transaction against provider settlement reports.
- Complete legal, KYC/AML, sanctions, tax, and consumer-protection review.
- Never seed demo data or enable simulation endpoints in production.

## Payment and external services

No Stripe, PayPal, or custody provider is integrated. The deliberate seam is
`app/services/payments.py`:

- `PaymentProviderStub.create_deposit_intent(...)` — replace with a hosted
  checkout or custody deposit-address request.
- `PaymentProviderStub.create_payout(...)` — replace with an idempotent payout
  call.
- `validate_wallet_address`, `validate_source_address`,
  `validate_destination_address`, and `validate_tx_hash` perform format checks
  only. A real integration must verify webhook signatures and on-chain/provider
  settlement.

Recommended production flow:

1. Create a provider intent and persist its provider ID on the pending
   transaction.
2. Receive a signed webhook.
3. Verify the signature and replay window.
4. Call the idempotent wallet service using the provider event ID as the
   idempotency key.
5. Reconcile the ledger against a provider settlement report.

The current demo confirmation routes simulate steps 2–4. They are not webhook
handlers and must not be exposed in production.

### Daily return settlement scheduler

Authenticated requests also catch up due credits for the signed-in member. For
unattended settlement, install the example systemd service and timer from
`deploy/systemd/` on the VPS. They use the deployment's actual app paths and
`/etc/hopesscale.env`, and invoke the idempotent `credit-returns` command every
five minutes. A run never credits early: each credit still requires the exact
24-hour eligibility time. If the timer is late or the host was offline, the
next run catches up any due daily credits without duplicates.

The unit files are templates only. They are not installed or enabled by this
code update. Review them and install them as a separate production deployment
step after local tests and a production backup.

## Tests

```bash
pytest -q .\tests
```

The suite uses an in-memory SQLite database, CSRF disabled, and rate limiting
disabled. It covers:

- signup, invite-code joining, duplicate email, login failure/success, open
  redirect protection, session requirements;
- deposit limits, duplicate hashes, withdrawal reservation/refund/approval;
- cross-tenant object access attempts;
- five-level commission distribution, cap, idempotency, and wallet effects;
- return catch-up, no double payment, maturity, and per-user portfolio isolation;
- security headers, CSP, CSRF rejection, production fail-closed configuration;
- money parsing, half-up basis points, date clamping, masking, and chart helpers.

## Prototype limitations

- Simulated returns and referral percentages are fictional illustrations.
- No real payment provider, webhook verification, KYC, AML, or custody.
- No email, password reset, MFA, or notification system.
- No administrative back office; demo review actions are per-user simulations.
- SQLite is used locally; `db.create_all()` is not a migration strategy.
- In-memory rate limits are per process.
- No market pricing, secondary transfers, or tax reporting.

See [`docs/architecture.md`](docs/architecture.md) for request diagrams, the
data model, state machines, and integration boundaries.


testin 123

### Member IDs and invitation links

New accounts receive a unique 10-character alphanumeric member/referral ID using an unambiguous 31-symbol uppercase-letter and number alphabet (about 49.5 bits of random-code space). The database enforces uniqueness. Members can copy their ID or invitation URL from the dashboard and share the URL using WhatsApp, Telegram, Facebook, X, LinkedIn, or the browser's native share sheet where supported. Direct share links do not require paid social-media API subscriptions.

For an existing database containing older IDs, run `flask --app run.py migrate-member-ids --confirm MIGRATE` once after deploying this code. This changes only IDs that do not already match the 10-character format. Previously shared URLs for changed IDs will stop working; historical referral records retain the original code snapshot.
