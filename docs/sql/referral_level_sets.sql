-- PostgreSQL 18. Run in a reviewed maintenance window after application backup.
-- Additive and transactional. Never recalculates commissions or changes balances.
BEGIN;
DO $$
BEGIN
  IF to_regclass('public.referral_level_sets') IS NULL AND (
       to_regclass('public.referral_memberships') IS NOT NULL OR
       to_regclass('public.referral_deposit_snapshots') IS NOT NULL OR
       to_regclass('public.referral_awards') IS NOT NULL OR
       to_regclass('public.referral_audit') IS NOT NULL
     ) THEN
    RAISE EXCEPTION 'Partial referral set schema found; manual review required';
  END IF;
  IF to_regclass('public.referral_level_sets') IS NOT NULL AND
     obj_description(to_regclass('public.referral_level_sets'), 'pg_class')
       IS DISTINCT FROM 'hopesscale:referral-sets:v1' THEN
    RAISE EXCEPTION 'Unrecognized referral set schema; manual review required';
  END IF;
  IF EXISTS (
    SELECT 1 FROM referrals r JOIN users p ON p.id=r.referrer_id
    JOIN users c ON c.id=r.referred_user_id
    WHERE p.tenant_id<>r.tenant_id OR c.tenant_id<>r.tenant_id OR p.id=c.id
  ) THEN RAISE EXCEPTION 'Invalid legacy referral tenant or self relationship'; END IF;
  IF EXISTS (SELECT 1 FROM users WHERE referral_code !~ '^([ABCDEFGHJKMNPQRSTUVWXYZ23456789]{8}|[ABCDEFGHJKMNPQRSTUVWXYZ23456789]{10})$')
    THEN RAISE EXCEPTION 'Invalid legacy referral codes; review before migration'; END IF;
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS uq_user_id_tenant ON users(id, tenant_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_transaction_id_tenant ON transactions(id, tenant_id);

CREATE TABLE IF NOT EXISTS referral_level_sets (
  id uuid NOT NULL, tenant_id uuid NOT NULL,
  owner_id uuid NOT NULL, is_initial boolean NOT NULL, status varchar(16) NOT NULL,
  code varchar(16), approved_at timestamptz, reviewed_by_id uuid,
  created_at timestamptz NOT NULL, updated_at timestamptz NOT NULL,
  CONSTRAINT pk_referral_level_sets PRIMARY KEY(id),
  CONSTRAINT fk_referral_level_sets_tenant_id_tenants FOREIGN KEY(tenant_id) REFERENCES tenants(id) ON DELETE RESTRICT,
  CONSTRAINT uq_ref_set_id_tenant UNIQUE(id,tenant_id),
  CONSTRAINT fk_ref_set_owner_tenant FOREIGN KEY(owner_id,tenant_id) REFERENCES users(id,tenant_id) ON DELETE RESTRICT,
  CONSTRAINT fk_ref_set_reviewer_tenant FOREIGN KEY(reviewed_by_id,tenant_id) REFERENCES users(id,tenant_id) ON DELETE RESTRICT,
  CONSTRAINT ck_referral_level_sets_ref_set_status CHECK(status IN ('pending','approved','rejected','suspended')),
  CONSTRAINT ck_referral_level_sets_ref_set_approved_code CHECK(status NOT IN ('approved','suspended') OR (code IS NOT NULL AND approved_at IS NOT NULL)),
  CONSTRAINT uq_referral_level_sets_code UNIQUE(code)
);
COMMENT ON TABLE referral_level_sets IS 'hopesscale:referral-sets:v1';
CREATE UNIQUE INDEX IF NOT EXISTS uq_ref_initial_owner ON referral_level_sets(owner_id) WHERE is_initial=true;
CREATE INDEX IF NOT EXISTS ix_ref_set_tenant ON referral_level_sets(tenant_id);
CREATE INDEX IF NOT EXISTS ix_ref_set_owner ON referral_level_sets(owner_id);

CREATE TABLE IF NOT EXISTS referral_memberships (
  id uuid NOT NULL, tenant_id uuid NOT NULL,
  user_id uuid NOT NULL, level_set_id uuid NOT NULL, code_used varchar(16) NOT NULL,
  active boolean NOT NULL, created_at timestamptz NOT NULL, updated_at timestamptz NOT NULL,
  CONSTRAINT pk_referral_memberships PRIMARY KEY(id),
  CONSTRAINT fk_referral_memberships_tenant_id_tenants FOREIGN KEY(tenant_id) REFERENCES tenants(id) ON DELETE RESTRICT,
  CONSTRAINT uq_ref_membership_user UNIQUE(user_id),
  CONSTRAINT fk_ref_member_set_tenant FOREIGN KEY(level_set_id,tenant_id) REFERENCES referral_level_sets(id,tenant_id) ON DELETE RESTRICT,
  CONSTRAINT fk_ref_member_user_tenant FOREIGN KEY(user_id,tenant_id) REFERENCES users(id,tenant_id) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS ix_ref_member_set ON referral_memberships(level_set_id);
CREATE INDEX IF NOT EXISTS ix_ref_member_tenant ON referral_memberships(tenant_id);

CREATE TABLE IF NOT EXISTS referral_deposit_snapshots (
  id uuid NOT NULL, tenant_id uuid NOT NULL,
  deposit_id uuid NOT NULL, state varchar(16) NOT NULL, recipients json NOT NULL,
  reviewed_by_id uuid, created_at timestamptz NOT NULL, updated_at timestamptz NOT NULL,
  CONSTRAINT pk_referral_deposit_snapshots PRIMARY KEY(id),
  CONSTRAINT fk_referral_deposit_snapshots_tenant_id_tenants FOREIGN KEY(tenant_id) REFERENCES tenants(id) ON DELETE RESTRICT,
  CONSTRAINT uq_referral_deposit_snapshots_deposit_id UNIQUE(deposit_id),
  CONSTRAINT fk_ref_snapshot_deposit_tenant FOREIGN KEY(deposit_id,tenant_id) REFERENCES transactions(id,tenant_id) ON DELETE RESTRICT,
  CONSTRAINT fk_ref_snapshot_reviewer_tenant FOREIGN KEY(reviewed_by_id,tenant_id) REFERENCES users(id,tenant_id) ON DELETE RESTRICT,
  CONSTRAINT ck_referral_deposit_snapshots_ref_snapshot_state CHECK(state IN ('ready','review'))
);
CREATE INDEX IF NOT EXISTS ix_ref_snapshot_tenant ON referral_deposit_snapshots(tenant_id);

CREATE TABLE IF NOT EXISTS referral_awards (
  id uuid NOT NULL, tenant_id uuid NOT NULL,
  deposit_id uuid NOT NULL, beneficiary_id uuid NOT NULL, level_set_id uuid NOT NULL,
  transaction_id uuid NOT NULL, level integer NOT NULL, rate_bps integer NOT NULL,
  amount_cents bigint NOT NULL, created_at timestamptz NOT NULL, updated_at timestamptz NOT NULL,
  CONSTRAINT pk_referral_awards PRIMARY KEY(id),
  CONSTRAINT fk_referral_awards_tenant_id_tenants FOREIGN KEY(tenant_id) REFERENCES tenants(id) ON DELETE RESTRICT,
  CONSTRAINT uq_referral_awards_transaction_id UNIQUE(transaction_id),
  CONSTRAINT uq_ref_award_deposit_recipient UNIQUE(tenant_id,deposit_id,beneficiary_id),
  CONSTRAINT fk_ref_award_deposit_tenant FOREIGN KEY(deposit_id,tenant_id) REFERENCES transactions(id,tenant_id) ON DELETE RESTRICT,
  CONSTRAINT fk_ref_award_beneficiary_tenant FOREIGN KEY(beneficiary_id,tenant_id) REFERENCES users(id,tenant_id) ON DELETE RESTRICT,
  CONSTRAINT fk_ref_award_set_tenant FOREIGN KEY(level_set_id,tenant_id) REFERENCES referral_level_sets(id,tenant_id) ON DELETE RESTRICT,
  CONSTRAINT fk_ref_award_transaction_tenant FOREIGN KEY(transaction_id,tenant_id) REFERENCES transactions(id,tenant_id) ON DELETE RESTRICT,
  CONSTRAINT ck_referral_awards_ref_award_level CHECK(level BETWEEN 1 AND 5),
  CONSTRAINT ck_referral_awards_ref_award_amount CHECK(rate_bps BETWEEN 0 AND 10000 AND amount_cents>0)
);
CREATE INDEX IF NOT EXISTS ix_ref_award_tenant ON referral_awards(tenant_id);

CREATE TABLE IF NOT EXISTS referral_audit (
  id uuid NOT NULL, tenant_id uuid NOT NULL,
  actor_id uuid NOT NULL, action varchar(40) NOT NULL, target_id uuid NOT NULL,
  details json NOT NULL, created_at timestamptz NOT NULL, updated_at timestamptz NOT NULL,
  CONSTRAINT pk_referral_audit PRIMARY KEY(id),
  CONSTRAINT fk_referral_audit_tenant_id_tenants FOREIGN KEY(tenant_id) REFERENCES tenants(id) ON DELETE RESTRICT,
  CONSTRAINT fk_ref_audit_actor_tenant FOREIGN KEY(actor_id,tenant_id) REFERENCES users(id,tenant_id) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS ix_ref_audit_tenant ON referral_audit(tenant_id);

-- CREATE TABLE IF NOT EXISTS does not repair an existing marked table. Verify
-- its structure before any legacy rows are copied or pending deposits changed.
DO $$
DECLARE
  item record;
  found_type text;
  found_nullable text;
  found_length integer;
  found_definition text;
  found_index text;
  found_target oid;
  found_source oid;
  found_local_attnums smallint[];
  found_target_attnums smallint[];
  found_local_columns text[];
  found_target_columns text[];
  found_delete_action "char";
  found_fk boolean;
BEGIN
  FOR item IN
    SELECT * FROM (VALUES
      ('referral_level_sets','id','uuid','NO',NULL::integer),
      ('referral_level_sets','tenant_id','uuid','NO',NULL::integer),
      ('referral_level_sets','owner_id','uuid','NO',NULL::integer),
      ('referral_level_sets','is_initial','bool','NO',NULL::integer),
      ('referral_level_sets','status','varchar','NO',16),
      ('referral_level_sets','code','varchar','YES',16),
      ('referral_level_sets','approved_at','timestamptz','YES',NULL::integer),
      ('referral_level_sets','reviewed_by_id','uuid','YES',NULL::integer),
      ('referral_level_sets','created_at','timestamptz','NO',NULL::integer),
      ('referral_level_sets','updated_at','timestamptz','NO',NULL::integer),
      ('referral_memberships','id','uuid','NO',NULL::integer),
      ('referral_memberships','tenant_id','uuid','NO',NULL::integer),
      ('referral_memberships','user_id','uuid','NO',NULL::integer),
      ('referral_memberships','level_set_id','uuid','NO',NULL::integer),
      ('referral_memberships','code_used','varchar','NO',16),
      ('referral_memberships','active','bool','NO',NULL::integer),
      ('referral_memberships','created_at','timestamptz','NO',NULL::integer),
      ('referral_memberships','updated_at','timestamptz','NO',NULL::integer),
      ('referral_deposit_snapshots','id','uuid','NO',NULL::integer),
      ('referral_deposit_snapshots','tenant_id','uuid','NO',NULL::integer),
      ('referral_deposit_snapshots','deposit_id','uuid','NO',NULL::integer),
      ('referral_deposit_snapshots','state','varchar','NO',16),
      ('referral_deposit_snapshots','recipients','json','NO',NULL::integer),
      ('referral_deposit_snapshots','reviewed_by_id','uuid','YES',NULL::integer),
      ('referral_deposit_snapshots','created_at','timestamptz','NO',NULL::integer),
      ('referral_deposit_snapshots','updated_at','timestamptz','NO',NULL::integer),
      ('referral_awards','id','uuid','NO',NULL::integer),
      ('referral_awards','tenant_id','uuid','NO',NULL::integer),
      ('referral_awards','deposit_id','uuid','NO',NULL::integer),
      ('referral_awards','beneficiary_id','uuid','NO',NULL::integer),
      ('referral_awards','level_set_id','uuid','NO',NULL::integer),
      ('referral_awards','transaction_id','uuid','NO',NULL::integer),
      ('referral_awards','level','int4','NO',NULL::integer),
      ('referral_awards','rate_bps','int4','NO',NULL::integer),
      ('referral_awards','amount_cents','int8','NO',NULL::integer),
      ('referral_awards','created_at','timestamptz','NO',NULL::integer),
      ('referral_awards','updated_at','timestamptz','NO',NULL::integer),
      ('referral_audit','id','uuid','NO',NULL::integer),
      ('referral_audit','tenant_id','uuid','NO',NULL::integer),
      ('referral_audit','actor_id','uuid','NO',NULL::integer),
      ('referral_audit','action','varchar','NO',40),
      ('referral_audit','target_id','uuid','NO',NULL::integer),
      ('referral_audit','details','json','NO',NULL::integer),
      ('referral_audit','created_at','timestamptz','NO',NULL::integer),
      ('referral_audit','updated_at','timestamptz','NO',NULL::integer)
    ) AS required(table_name,column_name,udt_name,is_nullable,char_length)
  LOOP
    SELECT c.udt_name,c.is_nullable,c.character_maximum_length
      INTO found_type,found_nullable,found_length
    FROM information_schema.columns c
    WHERE c.table_schema=current_schema() AND c.table_name=item.table_name
      AND c.column_name=item.column_name;
    IF NOT FOUND OR found_type IS DISTINCT FROM item.udt_name
       OR found_nullable IS DISTINCT FROM item.is_nullable
       OR found_length IS DISTINCT FROM item.char_length THEN
      RAISE EXCEPTION 'Incompatible referral schema column %.%',item.table_name,item.column_name;
    END IF;
  END LOOP;

  FOR item IN
    SELECT * FROM (VALUES
      ('referral_level_sets','pk_referral_level_sets','p','primarykey(id)'),
      ('referral_level_sets','uq_ref_set_id_tenant','u','unique(id,tenant_id)'),
      ('referral_level_sets','uq_referral_level_sets_code','u','unique(code)'),
      ('referral_level_sets','fk_referral_level_sets_tenant_id_tenants','f',''),
      ('referral_level_sets','fk_ref_set_owner_tenant','f',''),
      ('referral_level_sets','fk_ref_set_reviewer_tenant','f',''),
      ('referral_level_sets','ck_referral_level_sets_ref_set_status','c',''),
      ('referral_level_sets','ck_referral_level_sets_ref_set_approved_code','c',''),
      ('referral_memberships','pk_referral_memberships','p','primarykey(id)'),
      ('referral_memberships','uq_ref_membership_user','u','unique(user_id)'),
      ('referral_memberships','fk_referral_memberships_tenant_id_tenants','f',''),
      ('referral_memberships','fk_ref_member_set_tenant','f',''),
      ('referral_memberships','fk_ref_member_user_tenant','f',''),
      ('referral_deposit_snapshots','pk_referral_deposit_snapshots','p','primarykey(id)'),
      ('referral_deposit_snapshots','uq_referral_deposit_snapshots_deposit_id','u','unique(deposit_id)'),
      ('referral_deposit_snapshots','fk_referral_deposit_snapshots_tenant_id_tenants','f',''),
      ('referral_deposit_snapshots','fk_ref_snapshot_deposit_tenant','f',''),
      ('referral_deposit_snapshots','fk_ref_snapshot_reviewer_tenant','f',''),
      ('referral_deposit_snapshots','ck_referral_deposit_snapshots_ref_snapshot_state','c',''),
      ('referral_awards','pk_referral_awards','p','primarykey(id)'),
      ('referral_awards','uq_ref_award_deposit_recipient','u','unique(tenant_id,deposit_id,beneficiary_id)'),
      ('referral_awards','uq_referral_awards_transaction_id','u','unique(transaction_id)'),
      ('referral_awards','fk_referral_awards_tenant_id_tenants','f',''),
      ('referral_awards','fk_ref_award_deposit_tenant','f',''),
      ('referral_awards','fk_ref_award_beneficiary_tenant','f',''),
      ('referral_awards','fk_ref_award_set_tenant','f',''),
      ('referral_awards','fk_ref_award_transaction_tenant','f',''),
      ('referral_awards','ck_referral_awards_ref_award_level','c',''),
      ('referral_awards','ck_referral_awards_ref_award_amount','c',''),
      ('referral_audit','pk_referral_audit','p','primarykey(id)'),
      ('referral_audit','fk_referral_audit_tenant_id_tenants','f',''),
      ('referral_audit','fk_ref_audit_actor_tenant','f','')
    ) AS required(table_name,constraint_name,constraint_type,definition_fragment)
  LOOP
    SELECT c.contype,regexp_replace(regexp_replace(lower(pg_get_constraintdef(c.oid)),
      'references[a-z0-9_]+[.]','references','g'),'\s','','g')
      INTO found_type,found_definition
    FROM pg_constraint c JOIN pg_class t ON t.oid=c.conrelid
    JOIN pg_namespace n ON n.oid=t.relnamespace
    WHERE n.nspname=current_schema() AND t.relname=item.table_name AND c.conname=item.constraint_name;
    IF NOT FOUND OR found_type IS DISTINCT FROM item.constraint_type
       OR (item.definition_fragment<>'' AND position(item.definition_fragment in found_definition)=0) THEN
      RAISE EXCEPTION 'Missing or incompatible referral constraint %.% actual=%',item.table_name,item.constraint_name,found_definition;
    END IF;
  END LOOP;

  FOR item IN
    SELECT * FROM (VALUES
      ('referral_level_sets','fk_referral_level_sets_tenant_id_tenants',ARRAY['tenant_id']::text[],'tenants',ARRAY['id']::text[]),
      ('referral_level_sets','fk_ref_set_owner_tenant',ARRAY['owner_id','tenant_id']::text[],'users',ARRAY['id','tenant_id']::text[]),
      ('referral_level_sets','fk_ref_set_reviewer_tenant',ARRAY['reviewed_by_id','tenant_id']::text[],'users',ARRAY['id','tenant_id']::text[]),
      ('referral_memberships','fk_referral_memberships_tenant_id_tenants',ARRAY['tenant_id']::text[],'tenants',ARRAY['id']::text[]),
      ('referral_memberships','fk_ref_member_set_tenant',ARRAY['level_set_id','tenant_id']::text[],'referral_level_sets',ARRAY['id','tenant_id']::text[]),
      ('referral_memberships','fk_ref_member_user_tenant',ARRAY['user_id','tenant_id']::text[],'users',ARRAY['id','tenant_id']::text[]),
      ('referral_deposit_snapshots','fk_referral_deposit_snapshots_tenant_id_tenants',ARRAY['tenant_id']::text[],'tenants',ARRAY['id']::text[]),
      ('referral_deposit_snapshots','fk_ref_snapshot_deposit_tenant',ARRAY['deposit_id','tenant_id']::text[],'transactions',ARRAY['id','tenant_id']::text[]),
      ('referral_deposit_snapshots','fk_ref_snapshot_reviewer_tenant',ARRAY['reviewed_by_id','tenant_id']::text[],'users',ARRAY['id','tenant_id']::text[]),
      ('referral_awards','fk_referral_awards_tenant_id_tenants',ARRAY['tenant_id']::text[],'tenants',ARRAY['id']::text[]),
      ('referral_awards','fk_ref_award_deposit_tenant',ARRAY['deposit_id','tenant_id']::text[],'transactions',ARRAY['id','tenant_id']::text[]),
      ('referral_awards','fk_ref_award_beneficiary_tenant',ARRAY['beneficiary_id','tenant_id']::text[],'users',ARRAY['id','tenant_id']::text[]),
      ('referral_awards','fk_ref_award_set_tenant',ARRAY['level_set_id','tenant_id']::text[],'referral_level_sets',ARRAY['id','tenant_id']::text[]),
      ('referral_awards','fk_ref_award_transaction_tenant',ARRAY['transaction_id','tenant_id']::text[],'transactions',ARRAY['id','tenant_id']::text[]),
      ('referral_audit','fk_referral_audit_tenant_id_tenants',ARRAY['tenant_id']::text[],'tenants',ARRAY['id']::text[]),
      ('referral_audit','fk_ref_audit_actor_tenant',ARRAY['actor_id','tenant_id']::text[],'users',ARRAY['id','tenant_id']::text[])
    ) AS required(table_name,constraint_name,local_columns,target_table,target_columns)
  LOOP
    SELECT c.conrelid,c.confrelid,c.conkey,c.confkey,c.confdeltype
      INTO found_source,found_target,found_local_attnums,found_target_attnums,found_delete_action
    FROM pg_constraint c JOIN pg_class t ON t.oid=c.conrelid
    JOIN pg_namespace n ON n.oid=t.relnamespace
    WHERE n.nspname=current_schema() AND t.relname=item.table_name
      AND c.conname=item.constraint_name AND c.contype='f';
    found_fk := FOUND;
    SELECT array_agg(a.attname ORDER BY k.ordinality) INTO found_local_columns
    FROM unnest(found_local_attnums) WITH ORDINALITY k(attnum,ordinality)
    JOIN pg_attribute a ON a.attrelid=found_source AND a.attnum=k.attnum;
    SELECT array_agg(a.attname ORDER BY k.ordinality) INTO found_target_columns
    FROM unnest(found_target_attnums) WITH ORDINALITY k(attnum,ordinality)
    JOIN pg_attribute a ON a.attrelid=found_target AND a.attnum=k.attnum;
    IF NOT found_fk OR (SELECT relname FROM pg_class WHERE oid=found_target) IS DISTINCT FROM item.target_table
       OR found_local_columns IS DISTINCT FROM item.local_columns
       OR found_target_columns IS DISTINCT FROM item.target_columns
       OR found_delete_action IS DISTINCT FROM 'r' THEN
      RAISE EXCEPTION 'Missing or incompatible referral foreign key %.% target=% local=% expected_local=% remote=% expected_remote=% delete=%',
        item.table_name,item.constraint_name,(SELECT relname FROM pg_class WHERE oid=found_target),
        found_local_columns,item.local_columns,found_target_columns,item.target_columns,found_delete_action;
    END IF;
  END LOOP;

  FOR item IN
    SELECT * FROM (VALUES
      ('ck_referral_level_sets_ref_set_status',ARRAY['status','any','pending','approved','rejected','suspended']::text[]),
      ('ck_referral_level_sets_ref_set_approved_code',ARRAY['status','approved','suspended','or','codeisnotnull','approved_atisnotnull']::text[]),
      ('ck_referral_deposit_snapshots_ref_snapshot_state',ARRAY['state','any','ready','review']::text[]),
      ('ck_referral_awards_ref_award_level',ARRAY['level>=1','level<=5']::text[]),
      ('ck_referral_awards_ref_award_amount',ARRAY['rate_bps>=0','rate_bps<=10000','amount_cents>0']::text[])
    ) AS required(constraint_name,terms)
  LOOP
    SELECT regexp_replace(regexp_replace(lower(pg_get_constraintdef(c.oid)),
      'references[a-z0-9_]+[.]','references','g'),'\s','','g')
      INTO found_definition
    FROM pg_constraint c JOIN pg_namespace n ON n.oid=c.connamespace
    WHERE n.nspname=current_schema() AND c.conname=item.constraint_name AND c.contype='c';
    IF NOT FOUND OR EXISTS (
      SELECT 1 FROM unnest(item.terms) term WHERE position(term in found_definition)=0
    ) THEN
      RAISE EXCEPTION 'Missing or incompatible referral check constraint %',item.constraint_name;
    END IF;
  END LOOP;

  FOR item IN
    SELECT * FROM (VALUES
      ('uq_user_id_tenant','users','(id,tenant_id)',true,''),
      ('uq_transaction_id_tenant','transactions','(id,tenant_id)',true,''),
      ('uq_ref_initial_owner','referral_level_sets','(owner_id)',true,'is_initial=true'),
      ('ix_ref_set_tenant','referral_level_sets','(tenant_id)',false,''),
      ('ix_ref_set_owner','referral_level_sets','(owner_id)',false,''),
      ('ix_ref_member_set','referral_memberships','(level_set_id)',false,''),
      ('ix_ref_member_tenant','referral_memberships','(tenant_id)',false,''),
      ('ix_ref_snapshot_tenant','referral_deposit_snapshots','(tenant_id)',false,''),
      ('ix_ref_award_tenant','referral_awards','(tenant_id)',false,''),
      ('ix_ref_audit_tenant','referral_audit','(tenant_id)',false,'')
    ) AS required(index_name,table_name,key_columns,is_unique,predicate_fragment)
  LOOP
    SELECT replace(lower(p.indexdef),' ','') INTO found_index
    FROM pg_indexes p WHERE p.schemaname=current_schema() AND p.tablename=item.table_name
      AND p.indexname=item.index_name;
    IF NOT FOUND OR position(item.key_columns in found_index)=0
       OR (item.is_unique AND position('createuniqueindex' in found_index)=0)
       OR (item.predicate_fragment<>'' AND position(item.predicate_fragment in found_index)=0) THEN
      RAISE EXCEPTION 'Missing or incompatible referral index %',item.index_name;
    END IF;
  END LOOP;
END $$;

INSERT INTO referral_level_sets(id,tenant_id,owner_id,is_initial,status,code,approved_at,created_at,updated_at)
SELECT gen_random_uuid(),u.tenant_id,u.id,true,'approved',u.referral_code,u.created_at,u.created_at,u.updated_at
FROM users u
WHERE NOT EXISTS (SELECT 1 FROM referral_level_sets s WHERE s.owner_id=u.id AND s.is_initial);

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM users u JOIN referral_level_sets s ON s.owner_id=u.id AND s.is_initial
             WHERE s.code IS DISTINCT FROM u.referral_code) THEN
    RAISE EXCEPTION 'Initial referral code mismatch; review required';
  END IF;
END $$;

INSERT INTO referral_memberships(id,tenant_id,user_id,level_set_id,code_used,active,created_at,updated_at)
SELECT gen_random_uuid(),r.tenant_id,r.referred_user_id,s.id,r.code_used,r.status='active',r.created_at,r.updated_at
FROM referrals r JOIN referral_level_sets s ON s.owner_id=r.referrer_id AND s.tenant_id=r.tenant_id AND s.is_initial
WHERE NOT EXISTS (SELECT 1 FROM referral_memberships m WHERE m.user_id=r.referred_user_id);

DO $$
BEGIN
  IF EXISTS (
    WITH RECURSIVE walk AS (
      SELECT m.user_id AS origin,s.owner_id AS parent,ARRAY[m.user_id] AS visited,false AS cycle
      FROM referral_memberships m JOIN referral_level_sets s ON s.id=m.level_set_id
      UNION ALL
      SELECT w.origin,s.owner_id,w.visited || w.parent,w.parent=ANY(w.visited)
      FROM walk w JOIN referral_memberships m ON m.user_id=w.parent
      JOIN referral_level_sets s ON s.id=m.level_set_id WHERE NOT w.cycle
    ) SELECT 1 FROM walk WHERE cycle
  ) THEN RAISE EXCEPTION 'Referral cycle detected; review required'; END IF;
END $$;

-- Original attribution of old pending deposits is not recorded reliably.
-- Hold them for explicit administrator review; do not infer or issue payments.
INSERT INTO referral_deposit_snapshots(id,tenant_id,deposit_id,state,recipients,created_at,updated_at)
SELECT gen_random_uuid(),t.tenant_id,t.id,'review','[]'::json,now(),now()
FROM transactions t WHERE t.kind='deposit' AND t.status='pending'
ON CONFLICT(deposit_id) DO NOTHING;
COMMIT;
