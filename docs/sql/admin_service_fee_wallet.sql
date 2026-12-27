-- PostgreSQL 18 proposal. Review and authorize before execution.
-- Run both SQL files in one transaction (for example, a single-transaction
-- migration runner). Requires TEMP and DDL privileges. No ledger/balance DML.
-- Existing incompatible schemas or references abort rather than being rewritten.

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
    -- Serialize the two rollout scripts with each other.
    PERFORM pg_advisory_xact_lock(718170205);

    CREATE TABLE IF NOT EXISTS public.admin_fee_wallets (
        tenant_id uuid PRIMARY KEY,
        balance_cents bigint NOT NULL,
        created_at timestamptz NOT NULL,
        updated_at timestamptz NOT NULL
    );
    CREATE TABLE IF NOT EXISTS public.admin_fee_credits (
        id uuid PRIMARY KEY,
        tenant_id uuid NOT NULL,
        withdrawal_id uuid NOT NULL,
        amount_cents bigint NOT NULL,
        created_at timestamptz NOT NULL,
        updated_at timestamptz NOT NULL
    );

    -- Check the exact types and nullability required by the application.
    FOR r IN SELECT * FROM (VALUES
        ('tenants', 'id', 'uuid', true),
        ('transactions', 'id', 'uuid', true),
        ('transactions', 'tenant_id', 'uuid', true),
        ('admin_fee_wallets', 'tenant_id', 'uuid', true),
        ('admin_fee_wallets', 'balance_cents', 'bigint', true),
        ('admin_fee_wallets', 'created_at', 'timestamp with time zone', true),
        ('admin_fee_wallets', 'updated_at', 'timestamp with time zone', true),
        ('admin_fee_credits', 'id', 'uuid', true),
        ('admin_fee_credits', 'tenant_id', 'uuid', true),
        ('admin_fee_credits', 'withdrawal_id', 'uuid', true),
        ('admin_fee_credits', 'amount_cents', 'bigint', true),
        ('admin_fee_credits', 'created_at', 'timestamp with time zone', true),
        ('admin_fee_credits', 'updated_at', 'timestamp with time zone', true)
    ) AS v(table_name, column_name, type_name, not_null)
    LOOP
        IF NOT EXISTS (
            SELECT 1 FROM pg_attribute a
            WHERE a.attrelid = to_regclass(format('public.%I', r.table_name))
              AND a.attname = r.column_name AND a.attnum > 0 AND NOT a.attisdropped
              AND format_type(a.atttypid, a.atttypmod) = r.type_name
              AND a.attnotnull = r.not_null
        ) THEN
            RAISE EXCEPTION 'Incompatible column public.%.%', r.table_name, r.column_name;
        END IF;
    END LOOP;
    IF (SELECT count(*) FROM pg_attribute WHERE attrelid = 'public.admin_fee_wallets'::regclass AND attnum > 0 AND NOT attisdropped) <> 4 THEN
        RAISE EXCEPTION 'Unexpected columns on public.admin_fee_wallets';
    END IF;
    IF (SELECT count(*) FROM pg_attribute WHERE attrelid = 'public.admin_fee_credits'::regclass AND attnum > 0 AND NOT attisdropped) <> 6 THEN
        RAISE EXCEPTION 'Unexpected columns on public.admin_fee_credits';
    END IF;


    FOR r IN SELECT * FROM (VALUES
        ('admin_fee_wallets', 'tenant_id'),
        ('admin_fee_credits', 'id')
    ) AS v(table_name, col)
    LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_constraint c JOIN pg_attribute a
            ON a.attrelid = c.conrelid AND a.attname = r.col AND NOT a.attisdropped
            WHERE c.conrelid = to_regclass(format('public.%I', r.table_name))
              AND c.contype = 'p' AND c.conkey = ARRAY[a.attnum]::smallint[]) THEN
            RAISE EXCEPTION 'Unexpected primary key on %', r.table_name;
        END IF;
    END LOOP;


    -- Reuse only valid, immediate, nonpartial unique indexes with matching keys.
    FOR r IN SELECT * FROM (VALUES
        ('transactions', 'uq_hs_transactions_tenant_id', ARRAY['tenant_id', 'id']::text[]),
        ('admin_fee_credits', 'uq_hs_fee_credit_withdrawal', ARRAY['withdrawal_id']::text[])
    ) AS v(table_name, index_name, cols)
    LOOP
        tbl := to_regclass(format('public.%I', r.table_name));
        SELECT array_agg(a.attnum::smallint ORDER BY x.ord) INTO key_nums
        FROM unnest(r.cols) WITH ORDINALITY x(col, ord)
        JOIN pg_attribute a ON a.attrelid = tbl AND a.attname = x.col AND NOT a.attisdropped;
        IF cardinality(key_nums) IS DISTINCT FROM cardinality(r.cols) THEN
            RAISE EXCEPTION 'Missing index columns on %', tbl;
        END IF;
        IF NOT EXISTS (
            SELECT 1 FROM pg_index i
            WHERE i.indrelid = tbl AND i.indisunique AND i.indisvalid AND i.indimmediate
              AND i.indpred IS NULL AND i.indexprs IS NULL
              AND i.indnkeyatts = cardinality(key_nums)
              AND (SELECT array_agg(k.attnum::smallint ORDER BY k.ord)
                   FROM unnest(i.indkey::smallint[]) WITH ORDINALITY k(attnum, ord)
                   WHERE k.ord <= i.indnkeyatts) = key_nums
        ) THEN
            EXECUTE format('CREATE UNIQUE INDEX %I ON public.%I (%s)', r.index_name, r.table_name,
                (SELECT string_agg(format('%I', x.col), ', ' ORDER BY x.ord) FROM unnest(r.cols) WITH ORDINALITY x(col, ord)));
        END IF;
    END LOOP;


    -- Validate existing equivalent foreign keys or add fully validated constraints.
    FOR r IN SELECT * FROM (VALUES
        ('admin_fee_wallets', 'fk_hs_fee_wallet_tenant', ARRAY['tenant_id']::text[], 'tenants', ARRAY['id']::text[]),
        ('admin_fee_credits', 'fk_hs_fee_credit_wallet', ARRAY['tenant_id']::text[], 'admin_fee_wallets', ARRAY['tenant_id']::text[]),
        ('admin_fee_credits', 'fk_hs_fee_credit_withdrawal_tenant', ARRAY['tenant_id', 'withdrawal_id']::text[], 'transactions', ARRAY['tenant_id', 'id']::text[])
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
            RAISE EXCEPTION 'Missing foreign key columns for %', r.constraint_name;
        END IF;
        IF EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conrelid = tbl
                   AND c.conname = r.constraint_name
                   AND NOT (c.contype = 'f' AND c.conkey = key_nums AND c.confrelid = parent_tbl
                       AND c.confkey = ref_nums AND c.confdeltype = 'r' AND c.confupdtype = 'a' AND c.confmatchtype = 's' AND NOT c.condeferrable)) THEN
            RAISE EXCEPTION 'Conflicting constraint % on %', r.constraint_name, tbl;
        END IF;
        IF NOT EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conrelid = tbl AND c.contype = 'f'
            AND c.conkey = key_nums AND c.confrelid = parent_tbl AND c.confkey = ref_nums
            AND c.confdeltype = 'r' AND c.confupdtype = 'a' AND c.confmatchtype = 's' AND NOT c.condeferrable AND c.convalidated) THEN
            IF EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conrelid = tbl AND c.conname = r.constraint_name) THEN
                EXECUTE format('ALTER TABLE public.%I VALIDATE CONSTRAINT %I', r.table_name, r.constraint_name);
            ELSE
                EXECUTE format('ALTER TABLE public.%I ADD CONSTRAINT %I FOREIGN KEY (%s) REFERENCES public.%I (%s) ON DELETE RESTRICT',
                    r.table_name, r.constraint_name,
                    (SELECT string_agg(format('%I', x.col), ', ' ORDER BY x.ord) FROM unnest(r.cols) WITH ORDINALITY x(col, ord)), r.parent_name,
                    (SELECT string_agg(format('%I', x.col), ', ' ORDER BY x.ord) FROM unnest(r.parent_cols) WITH ORDINALITY x(col, ord)));
            END IF;
        END IF;
    END LOOP;


    -- A same-named index must match the requested table and key columns.
    FOR r IN SELECT * FROM (VALUES
        ('admin_fee_credits', 'ix_admin_fee_credits_tenant_id', ARRAY['tenant_id']::text[])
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

    -- Let PostgreSQL canonicalize the check expressions for repeat-run comparison.
    -- This session-local, empty reference table is removed at transaction end.
    EXECUTE format('CREATE TEMP TABLE %I (balance_cents bigint, amount_cents bigint, CONSTRAINT ck_hs_fee_wallet_balance CHECK (balance_cents >= 0), CONSTRAINT ck_hs_fee_credit_amount CHECK (amount_cents > 0)) ON COMMIT DROP', ref_name);
    FOR r IN SELECT * FROM (VALUES
        ('admin_fee_wallets', 'ck_hs_fee_wallet_balance', 'balance_cents >= 0'),
        ('admin_fee_credits', 'ck_hs_fee_credit_amount', 'amount_cents > 0')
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
            EXECUTE format('ALTER TABLE public.%I ADD CONSTRAINT %I CHECK (%s)',
                r.table_name, r.constraint_name, r.expression);
        END IF;
    END LOOP;
END;
$migration$;
