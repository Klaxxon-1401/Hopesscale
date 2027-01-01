# Local PostgreSQL concurrency tests

The opt-in suite targets PostgreSQL 18.7 at
`127.0.0.1:5432/hopesscale_concurrency_test` only. It uses the Windows
DPAPI credential created during local installation, readable by the same
Windows user. It does not use `DATABASE_URL` or print the password.

The fixture checks the connected database, address, port and server version.
It refuses a nonempty database, takes a session advisory lock, and creates
tables using SQLAlchemy metadata. It creates synthetic users and earnings.
It never drops tables or deletes records. After a run, the tables and test
records remain for inspection. A subsequent run will refuse the nonempty
database unless `--reuse-postgres-concurrency` is explicitly supplied.
Reuse checks the existing table names, column definitions and primary keys
before adding new synthetic records. It never recreates or drops tables.
Use the option only for this dedicated test database after confirming its
contents are synthetic.

Run the existing SQLite suite with

```powershell
.\.venv\Scripts\python.exe -m pytest -q -m "not postgres_concurrency"
```

With the dedicated database confirmed empty, run the PostgreSQL suite with

```powershell
.\.venv\Scripts\python.exe -m pytest -q -s --run-postgres-concurrency tests/postgres
```

For the separately authorized, pre-initialized Phase B validation database,
select it explicitly with `--postgres-phaseb-database`:

```powershell
.\.venv\Scripts\python.exe -B -m pytest -p no:cacheprovider -q -s `
  --run-postgres-concurrency --postgres-phaseb-database tests/postgres
```

That option selects only
`127.0.0.1:5432/hopesscale_phaseb_validation_test`. The fixture verifies the
server version, exact database, existing schema objects and model columns,
types, nullability and primary keys. It refuses an empty or incompatible
schema and never falls back to another database. Do not combine it with other
database-selection options.

For a previously verified synthetic run, add `--reuse-postgres-concurrency`
to the command above.

Without the opt-in flag the PostgreSQL tests skip. Each worker has a separate
Flask application context, SQLAlchemy session and PostgreSQL connection.
Workers synchronize at a barrier. Assertions read committed state through a
fresh SQLAlchemy session. PostgreSQL lock and statement timeouts bound waits.

The tests cover competing requests, duplicate tokens, competing approvals,
approval versus rejection, and failures after fee or refund writes. Failures
are reported for review without changing application accounting code.
