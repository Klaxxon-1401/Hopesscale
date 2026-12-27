-- PostgreSQL 18 proposal. Review and authorize before execution.
-- Run both SQL files in one transaction. Requires TEMP and DDL privileges.
-- No ledger or wallet DML. Incompatible existing schemas or data abort the migration.
DO $migration$
DECLARE
    r record;
    key_nums smallint[];
    ref_nums smallint[];
    ref_name text := '_hs_checks_' || replace(gen_random_uuid()::text, '-', '');
    wanted_expr text;
    actual_expr text;
    existing_valid boolean;
    tbl regclass;
    parent_tbl regclass;
BEGIN
    PERFORM set_config('search_path', 'pg_catalog, public', true);
    PERFORM pg_advisory_xact_lock(718170205);

    ALTER TABLE public.investments ADD COLUMN IF NOT EXISTS return_policy_version varchar(32);
    ALTER TABLE public.investments ADD COLUMN IF NOT EXISTS return_reconciliation_state varchar(16) NOT NULL DEFAULT 'review';
    ALTER TABLE public.investments ADD COLUMN IF NOT EXISTS return_reconciliation_reference varchar(160);
    ALTER TABLE public.investments ADD COLUMN IF NOT EXISTS accrued_periods integer NOT NULL DEFAULT 0;

    CREATE TABLE IF NOT EXISTS public.investment_return_settlements (
        id uuid PRIMARY KEY,
        tenant_id uuid NOT NULL,
        investment_id uuid NOT NULL,
        settlement_date date NOT NULL,
        cutoff_at timestamptz NOT NULL,
        amount_cents bigint NOT NULL,
        transaction_id uuid NOT NULL,
        created_at timestamptz NOT NULL,
        updated_at timestamptz NOT NULL
    );
    CREATE TABLE IF NOT EXISTS public.investment_return_accruals (
        id uuid PRIMARY KEY,
        tenant_id uuid NOT NULL,
        investment_id uuid NOT NULL,
        period_index integer NOT NULL,
        period_started_at timestamptz NOT NULL,
        period_ended_at timestamptz NOT NULL,
        amount_cents bigint NOT NULL,
        calculation_version varchar(32) NOT NULL,
        settlement_id uuid,
        historical_transaction_id uuid,
        created_at timestamptz NOT NULL,
        updated_at timestamptz NOT NULL
    );

    FOR r IN SELECT * FROM (VALUES
        ('tenants', 'id', 'uuid', true),
        ('investments', 'id', 'uuid', true),
        ('investments', 'tenant_id', 'uuid', true),
        ('investments', 'source_deposit_id', 'uuid', false),
        ('investments', 'monthly_return_base_cents', 'bigint', false),
        ('transactions', 'id', 'uuid', true),
        ('transactions', 'tenant_id', 'uuid', true),
        ('transactions', 'investment_id', 'uuid', false),
        ('investments', 'return_policy_version', 'character varying(32)', false),
        ('investments', 'return_reconciliation_state', 'character varying(16)', true),
        ('investments', 'return_reconciliation_reference', 'character varying(160)', false),
        ('investments', 'accrued_periods', 'integer', true),
        ('investment_return_settlements', 'id', 'uuid', true),
        ('investment_return_settlements', 'tenant_id', 'uuid', true),
        ('investment_return_settlements', 'investment_id', 'uuid', true),
        ('investment_return_settlements', 'settlement_date', 'date', true),
        ('investment_return_settlements', 'cutoff_at', 'timestamp with time zone', true),
        ('investment_return_settlements', 'amount_cents', 'bigint', true),
        ('investment_return_settlements', 'transaction_id', 'uuid', true),
        ('investment_return_settlements', 'created_at', 'timestamp with time zone', true),
        ('investment_return_settlements', 'updated_at', 'timestamp with time zone', true),
        ('investment_return_accruals', 'id', 'uuid', true),
        ('investment_return_accruals', 'tenant_id', 'uuid', true),
        ('investment_return_accruals', 'investment_id', 'uuid', true),
        ('investment_return_accruals', 'period_index', 'integer', true),
        ('investment_return_accruals', 'period_started_at', 'timestamp with time zone', true),
        ('investment_return_accruals', 'period_ended_at', 'timestamp with time zone', true),
        ('investment_return_accruals', 'amount_cents', 'bigint', true),
        ('investment_return_accruals', 'calculation_version', 'character varying(32)', true),
        ('investment_return_accruals', 'settlement_id', 'uuid', false),
        ('investment_return_accruals', 'historical_transaction_id', 'uuid', false),
        ('investment_return_accruals', 'created_at', 'timestamp with time zone', true),
        ('investment_return_accruals', 'updated_at', 'timestamp with time zone', true)
    ) AS v(table_name, column_name, type_name, not_null)
    LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_attribute a
            WHERE a.attrelid = to_regclass(format('public.%I', r.table_name))
              AND a.attname = r.column_name AND a.attnum > 0 AND NOT a.attisdropped
              AND format_type(a.atttypid, a.atttypmod) = r.type_name
              AND a.attnotnull = r.not_null) THEN
            RAISE EXCEPTION 'Incompatible column public.%.%', r.table_name, r.column_name;
        END IF;
    END LOOP;
    IF (SELECT count(*) FROM pg_attribute WHERE attrelid = 'public.investment_return_settlements'::regclass
        AND attnum > 0 AND NOT attisdropped) <> 9 THEN
        RAISE EXCEPTION 'Unexpected columns on public.investment_return_settlements';
    END IF;
    IF (SELECT count(*) FROM pg_attribute WHERE attrelid = 'public.investment_return_accruals'::regclass
        AND attnum > 0 AND NOT attisdropped) <> 12 THEN
        RAISE EXCEPTION 'Unexpected columns on public.investment_return_accruals';
    END IF;

    -- Setting defaults changes no existing row.
    ALTER TABLE public.investments ALTER COLUMN return_reconciliation_state SET DEFAULT 'review';
    ALTER TABLE public.investments ALTER COLUMN accrued_periods SET DEFAULT 0;

    FOR r IN SELECT * FROM (VALUES
        ('investment_return_settlements', 'id'),
        ('investment_return_accruals', 'id')
    ) AS v(table_name, col)
    LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_constraint c JOIN pg_attribute a
            ON a.attrelid = c.conrelid AND a.attname = r.col AND NOT a.attisdropped
            WHERE c.conrelid = to_regclass(format('public.%I', r.table_name))
              AND c.contype = 'p' AND c.conkey = ARRAY[a.attnum]::smallint[]) THEN
            RAISE EXCEPTION 'Unexpected primary key on %', r.table_name;
        END IF;
    END LOOP;

    FOR r IN SELECT * FROM (VALUES
        ('investments', 'uq_hs_investments_tenant_id', ARRAY['tenant_id', 'id']::text[]),
        ('transactions', 'uq_hs_transactions_tenant_id', ARRAY['tenant_id', 'id']::text[]),
        ('transactions', 'uq_hs_transactions_tenant_investment_id', ARRAY['tenant_id', 'investment_id', 'id']::text[]),
        ('investment_return_settlements', 'uq_hs_settlements_tenant_investment_id', ARRAY['tenant_id', 'investment_id', 'id']::text[]),
        ('investment_return_settlements', 'uq_hs_settlement_transaction', ARRAY['transaction_id']::text[]),
        ('investment_return_accruals', 'uq_hs_accrual_period', ARRAY['investment_id', 'period_index']::text[])
    ) AS v(table_name, index_name, cols)
    LOOP
        tbl := to_regclass(format('public.%I', r.table_name));
        SELECT array_agg(a.attnum::smallint ORDER BY x.ord) INTO key_nums
        FROM unnest(r.cols) WITH ORDINALITY x(col, ord)
        JOIN pg_attribute a ON a.attrelid = tbl AND a.attname = x.col AND NOT a.attisdropped;
        IF cardinality(key_nums) IS DISTINCT FROM cardinality(r.cols) THEN
            RAISE EXCEPTION 'Missing index columns on %', tbl;
        END IF;
        IF NOT EXISTS (SELECT 1 FROM pg_index i WHERE i.indrelid = tbl AND i.indisunique
            AND i.indisvalid AND i.indimmediate AND i.indpred IS NULL AND i.indexprs IS NULL
            AND i.indnkeyatts = cardinality(key_nums)
            AND (SELECT array_agg(k.attnum::smallint ORDER BY k.ord)
                 FROM unnest(i.indkey::smallint[]) WITH ORDINALITY k(attnum, ord)
                 WHERE k.ord <= i.indnkeyatts) = key_nums) THEN
            EXECUTE format('CREATE UNIQUE INDEX %I ON public.%I (%s)', r.index_name, r.table_name,
                (SELECT string_agg(format('%I', x.col), ', ' ORDER BY x.ord)
                 FROM unnest(r.cols) WITH ORDINALITY x(col, ord)));
        END IF;
    END LOOP;

    FOR r IN SELECT * FROM (VALUES
        ('transactions', 'fk_hs_transaction_investment_tenant', ARRAY['tenant_id', 'investment_id']::text[], 'investments', ARRAY['tenant_id', 'id']::text[]),
        ('investments', 'fk_hs_investment_deposit_tenant', ARRAY['tenant_id', 'source_deposit_id']::text[], 'transactions', ARRAY['tenant_id', 'id']::text[]),
        ('investment_return_settlements', 'fk_hs_settlement_tenant', ARRAY['tenant_id']::text[], 'tenants', ARRAY['id']::text[]),
        ('investment_return_settlements', 'fk_hs_settlement_investment', ARRAY['tenant_id', 'investment_id']::text[], 'investments', ARRAY['tenant_id', 'id']::text[]),
        ('investment_return_settlements', 'fk_hs_settlement_transaction', ARRAY['tenant_id', 'investment_id', 'transaction_id']::text[], 'transactions', ARRAY['tenant_id', 'investment_id', 'id']::text[]),
        ('investment_return_accruals', 'fk_hs_accrual_tenant', ARRAY['tenant_id']::text[], 'tenants', ARRAY['id']::text[]),
        ('investment_return_accruals', 'fk_hs_accrual_investment', ARRAY['tenant_id', 'investment_id']::text[], 'investments', ARRAY['tenant_id', 'id']::text[]),
        ('investment_return_accruals', 'fk_hs_accrual_settlement', ARRAY['tenant_id', 'investment_id', 'settlement_id']::text[], 'investment_return_settlements', ARRAY['tenant_id', 'investment_id', 'id']::text[]),
        ('investment_return_accruals', 'fk_hs_accrual_historical_transaction', ARRAY['tenant_id', 'investment_id', 'historical_transaction_id']::text[], 'transactions', ARRAY['tenant_id', 'investment_id', 'id']::text[])
    ) AS v(table_name, constraint_name, cols, parent_name, parent_cols)
    LOOP
        tbl := to_regclass(format('public.%I', r.table_name));
        parent_tbl := to_regclass(format('public.%I', r.parent_name));
        SELECT array_agg(a.attnum::smallint ORDER BY x.ord) INTO key_nums
        FROM unnest(r.cols) WITH ORDINALITY x(col, ord)
        JOIN pg_attribute a ON a.attrelid = tbl AND a.attname = x.col AND NOT a.attisdropped;
        SELECT array_agg(a.attnum::smallint ORDER BY x.ord) INTO ref_nums
        FROM unnest(r.parent_cols) WITH ORDINALITY x(col, ord)
        JOIN pg_attribute a ON a.attrelid = parent_tbl AND a.attname = x.col AND NOT a.attisdropped;
        IF cardinality(key_nums) IS DISTINCT FROM cardinality(r.cols)
            OR cardinality(ref_nums) IS DISTINCT FROM cardinality(r.parent_cols) THEN
            RAISE EXCEPTION 'Missing columns for %', r.constraint_name;
        END IF;
        IF EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conrelid = tbl AND c.conname = r.constraint_name
            AND NOT (c.contype = 'f' AND c.conkey = key_nums AND c.confrelid = parent_tbl
              AND c.confkey = ref_nums AND c.confdeltype = 'r' AND c.confupdtype = 'a'
              AND c.confmatchtype = 's' AND NOT c.condeferrable)) THEN
            RAISE EXCEPTION 'Conflicting constraint % on %', r.constraint_name, tbl;
        END IF;
        IF NOT EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conrelid = tbl AND c.contype = 'f'
            AND c.conkey = key_nums AND c.confrelid = parent_tbl AND c.confkey = ref_nums
            AND c.confdeltype = 'r' AND c.confupdtype = 'a' AND c.confmatchtype = 's'
            AND NOT c.condeferrable AND c.convalidated) THEN
            IF EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conrelid = tbl AND c.conname = r.constraint_name) THEN
                EXECUTE format('ALTER TABLE public.%I VALIDATE CONSTRAINT %I', r.table_name, r.constraint_name);
            ELSE
                EXECUTE format('ALTER TABLE public.%I ADD CONSTRAINT %I FOREIGN KEY (%s) REFERENCES public.%I (%s) ON DELETE RESTRICT',
                    r.table_name, r.constraint_name,
                    (SELECT string_agg(format('%I', x.col), ', ' ORDER BY x.ord) FROM unnest(r.cols) WITH ORDINALITY x(col, ord)),
                    r.parent_name,
                    (SELECT string_agg(format('%I', x.col), ', ' ORDER BY x.ord) FROM unnest(r.parent_cols) WITH ORDINALITY x(col, ord)));
            END IF;
        END IF;
    END LOOP;


    -- A same-named index must match the requested table and key columns.
    FOR r IN SELECT * FROM (VALUES
        ('investment_return_settlements', 'ix_return_settlement_tenant', ARRAY['tenant_id']::text[]),
        ('investment_return_settlements', 'ix_return_settlement_investment', ARRAY['investment_id']::text[]),
        ('investment_return_accruals', 'ix_return_accrual_tenant', ARRAY['tenant_id']::text[]),
        ('investment_return_accruals', 'ix_return_accrual_investment', ARRAY['investment_id']::text[]),
        ('investment_return_accruals', 'ix_return_accrual_settlement', ARRAY['settlement_id']::text[])
    ) AS v(table_name, index_name, cols)
    LOOP
        tbl := to_regclass(format('public.%I', r.table_name));
        SELECT array_agg(a.attnum::smallint ORDER BY x.ord) INTO key_nums
        FROM unnest(r.cols) WITH ORDINALITY x(col, ord)
        JOIN pg_attribute a ON a.attrelid = tbl AND a.attname = x.col AND NOT a.attisdropped;
        IF cardinality(key_nums) IS DISTINCT FROM cardinality(r.cols) THEN
            RAISE EXCEPTION 'Missing index columns on %', tbl;
        END IF;
        IF to_regclass(format('public.%I', r.index_name)) IS NULL THEN
            EXECUTE format('CREATE INDEX %I ON public.%I (%s)', r.index_name, r.table_name,
                (SELECT string_agg(format('%I', x.col), ', ' ORDER BY x.ord)
                 FROM unnest(r.cols) WITH ORDINALITY x(col, ord)));
        ELSIF NOT EXISTS (
            SELECT 1 FROM pg_index i WHERE i.indexrelid = to_regclass(format('public.%I', r.index_name))
              AND i.indrelid = tbl AND i.indisvalid AND NOT i.indisunique
              AND i.indpred IS NULL AND i.indexprs IS NULL AND i.indnkeyatts = cardinality(key_nums)
              AND (SELECT array_agg(k.attnum::smallint ORDER BY k.ord)
                   FROM unnest(i.indkey::smallint[]) WITH ORDINALITY k(attnum, ord)
                   WHERE k.ord <= i.indnkeyatts) = key_nums
        ) THEN
            RAISE EXCEPTION 'Conflicting index %', r.index_name;
        END IF;
    END LOOP;

    -- Compare canonical PostgreSQL check expressions on an empty temporary table.
    EXECUTE format('CREATE TEMP TABLE %I (return_reconciliation_state varchar(16), return_policy_version varchar(32), monthly_return_base_cents bigint, accrued_periods integer, period_index integer, amount_cents bigint, period_started_at timestamptz, period_ended_at timestamptz, settlement_id uuid, historical_transaction_id uuid, CONSTRAINT ck_hs_return_state CHECK (return_reconciliation_state IN (''review'', ''ready'')), CONSTRAINT ck_hs_accrued_periods CHECK (accrued_periods >= 0), CONSTRAINT ck_hs_ready_terms CHECK (return_reconciliation_state <> ''ready'' OR (return_policy_version IS NOT NULL AND length(trim(return_policy_version)) > 0 AND monthly_return_base_cents IS NOT NULL AND monthly_return_base_cents > 0)), CONSTRAINT ck_hs_settlement_amount CHECK (amount_cents > 0), CONSTRAINT ck_hs_accrual_period CHECK (period_index > 0), CONSTRAINT ck_hs_accrual_amount CHECK (amount_cents >= 0), CONSTRAINT ck_hs_accrual_dates CHECK (period_ended_at > period_started_at), CONSTRAINT ck_hs_accrual_single_payment CHECK (settlement_id IS NULL OR historical_transaction_id IS NULL)) ON COMMIT DROP', ref_name);
    FOR r IN SELECT * FROM (VALUES
        ('investments', 'ck_hs_return_state', 'return_reconciliation_state IN (''review'', ''ready'')'),
        ('investments', 'ck_hs_accrued_periods', 'accrued_periods >= 0'),
        ('investments', 'ck_hs_ready_terms', 'return_reconciliation_state <> ''ready'' OR (return_policy_version IS NOT NULL AND length(trim(return_policy_version)) > 0 AND monthly_return_base_cents IS NOT NULL AND monthly_return_base_cents > 0)'),
        ('investment_return_settlements', 'ck_hs_settlement_amount', 'amount_cents > 0'),
        ('investment_return_accruals', 'ck_hs_accrual_period', 'period_index > 0'),
        ('investment_return_accruals', 'ck_hs_accrual_amount', 'amount_cents >= 0'),
        ('investment_return_accruals', 'ck_hs_accrual_dates', 'period_ended_at > period_started_at'),
        ('investment_return_accruals', 'ck_hs_accrual_single_payment', 'settlement_id IS NULL OR historical_transaction_id IS NULL')
    ) AS v(table_name, constraint_name, expression)
    LOOP
        tbl := to_regclass(format('public.%I', r.table_name));
        SELECT pg_get_expr(c.conbin, c.conrelid) INTO wanted_expr FROM pg_constraint c
        WHERE c.conrelid = to_regclass(format('pg_temp.%I', ref_name)) AND c.conname = r.constraint_name;
        SELECT pg_get_expr(c.conbin, c.conrelid), c.convalidated INTO actual_expr, existing_valid
        FROM pg_constraint c WHERE c.conrelid = tbl AND c.conname = r.constraint_name AND c.contype = 'c';
        IF FOUND THEN
            IF actual_expr IS DISTINCT FROM wanted_expr THEN
                RAISE EXCEPTION 'Conflicting check % on %', r.constraint_name, tbl;
            END IF;
            IF NOT existing_valid THEN
                EXECUTE format('ALTER TABLE public.%I VALIDATE CONSTRAINT %I', r.table_name, r.constraint_name);
            END IF;
        ELSE
            IF EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conrelid = tbl AND c.conname = r.constraint_name) THEN
                RAISE EXCEPTION 'Conflicting constraint % on %', r.constraint_name, tbl;
            END IF;
            EXECUTE format('ALTER TABLE public.%I ADD CONSTRAINT %I CHECK (%s)', r.table_name, r.constraint_name, r.expression);
        END IF;
    END LOOP;
END;
$migration$;
