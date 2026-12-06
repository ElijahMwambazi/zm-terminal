-- Market data observability ledger: append-only EVIDENCE of source checks and ingestion runs (storage foundation only).
-- Design: docs/design/market-data-observability.md. Domain contract: apps/api/app/services/data_freshness.py.
--   market_data_observability_source_checks      one row per COMPLETED source check of one (dataset_key, source_key): when it ran, what it
--                                                established (success / no_publication / error), the source's latest observation identity
--                                                (typed columns, lossless) on success, a machine-readable error code on error.
--                                                NEVER_CHECKED is the ABSENCE of rows, never a row.
--   market_data_observability_ingestion_attempts one row per ingestion attempt, written BEFORE persistence work starts; optionally linked to a
--                                                source check of the SAME (dataset_key, source_key) by a composite foreign key.
--   market_data_observability_ingestion_results  at most one terminal row per attempt (success / error), written after it finished;
--                                                finished_at >= the attempt's started_at, enforced through a composite foreign key.
--   market_data_observability_latest_source_checks  read-only view: the latest check per (dataset_key, source_key) by checked_at, then id.
-- NO FRESHNESS IS STORED: no FRESH/STALE/UPDATE_MISSED/... column, table or view exists. Freshness stays a derived decision
-- (data_freshness.evaluate_freshness) from evidence, a policy and an explicit `now`. No raw payloads, messages, URLs or stack traces:
-- errors are bounded machine-readable codes. Evidence is INSERT-ONLY for every role (row triggers reject UPDATE/DELETE, statement triggers
-- reject TRUNCATE). recorded_at is a database audit time only; it never replaces checked_at, started_at or finished_at.
-- Nothing is inserted. Trigger function pins SET search_path = pg_catalog, pg_temp (SECURITY INVOKER). Install in `public`.
-- APPLICATION ROLE: this migration runs AFTER 015 on a clean install, so it grants ONLY its own new objects to the already-created application
-- role (SELECT, INSERT on the tables; SELECT on the view; USAGE, SELECT on the sequences, the repository's sequence convention; never UPDATE,
-- DELETE, TRUNCATE, REFERENCES, TRIGGER or ownership) and fails closed if the role is missing or is the admin role. Re-running 015 remains the
-- repository-wide convergence mechanism and applies the same policy (015 treats market_data_observability_* as append-only).
-- Additive and idempotent; run in a single transaction:
--   docker compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 --single-transaction' < db/init/018_market_data_observability.sql

-- Grammars (mirrored in data_observability.py): keys ^[a-z0-9][a-z0-9._-]*$ up to 128 characters; error codes
-- ^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$ up to 64 characters.

-- Python str.strip() blankness, explicitly independent of PostgreSQL locale/[:space:]. The regression suite compares this
-- entire set with Python's Unicode whitespace set; namespace text itself is preserved, including legitimate non-ASCII letters.
CREATE OR REPLACE FUNCTION market_data_observability_namespace_nonblank(value TEXT) RETURNS BOOLEAN AS $$
    SELECT value IS NOT NULL AND btrim(value,
        U&'\0009\000A\000B\000C\000D\001C\001D\001E\001F\0020\0085\00A0\1680\2000\2001\2002\2003\2004\2005\2006\2007\2008\2009\200A\2028\2029\202F\205F\3000') <> ''
$$ LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp;

CREATE TABLE IF NOT EXISTS market_data_observability_source_checks (
    id BIGSERIAL PRIMARY KEY,
    dataset_key TEXT NOT NULL CONSTRAINT mdo_source_checks_dataset_key
        CHECK (dataset_key ~ '^[a-z0-9][a-z0-9._-]*$' AND length(dataset_key) <= 128),
    source_key TEXT NOT NULL CONSTRAINT mdo_source_checks_source_key
        CHECK (source_key ~ '^[a-z0-9][a-z0-9._-]*$' AND length(source_key) <= 128),
    checked_at TIMESTAMPTZ NOT NULL,
    state TEXT NOT NULL CONSTRAINT mdo_source_checks_state CHECK (state IN ('success', 'no_publication', 'error')),
    observation_kind TEXT CONSTRAINT mdo_source_checks_observation_kind
        CHECK (observation_kind IN ('instant', 'date', 'month', 'quarter', 'year', 'ordinal')),
    observation_instant TIMESTAMPTZ,
    observation_date DATE,
    observation_year INTEGER CONSTRAINT mdo_source_checks_observation_year CHECK (observation_year BETWEEN 1 AND 9999),
    observation_subperiod SMALLINT,  -- month 1..12 or quarter 1..4, by observation_kind
    observation_ordinal BIGINT,  -- signed 64-bit, the freshness contract's ordinal range
    observation_namespace TEXT,
    observation_published_at TIMESTAMPTZ,
    error_code TEXT CONSTRAINT mdo_source_checks_error_code
        CHECK (error_code ~ '^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$' AND length(error_code) <= 64),
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),  -- audit only
    -- success carries an observation and no error code; no_publication carries neither; error carries only an error code.
    CONSTRAINT mdo_source_checks_state_shape CHECK (
        (state = 'success' AND observation_kind IS NOT NULL AND error_code IS NULL)
        OR (state = 'no_publication' AND observation_kind IS NULL AND error_code IS NULL)
        OR (state = 'error' AND observation_kind IS NULL AND error_code IS NOT NULL)
    ),
    CONSTRAINT mdo_source_checks_identity_key UNIQUE (id, dataset_key, source_key)  -- target of the attempts' composite link
);
-- CREATE TABLE IF NOT EXISTS does not retrofit checks. Replace this named check on every run so original 018 tables converge
-- too. Existing rows are validated; invalid historical evidence fails the migration transaction, never gets deleted or repaired.
-- COALESCE(..., false): a NULL CHECK would pass, so e.g. a month with a NULL subperiod must evaluate to FALSE.
ALTER TABLE market_data_observability_source_checks
    DROP CONSTRAINT IF EXISTS mdo_source_checks_observation_shape,
    ADD CONSTRAINT mdo_source_checks_observation_shape CHECK (COALESCE(
        CASE observation_kind
            WHEN 'instant' THEN observation_instant IS NOT NULL AND observation_date IS NULL AND observation_year IS NULL
                AND observation_subperiod IS NULL AND observation_ordinal IS NULL AND observation_namespace IS NULL
            WHEN 'date' THEN observation_date IS NOT NULL AND observation_instant IS NULL AND observation_year IS NULL
                AND observation_subperiod IS NULL AND observation_ordinal IS NULL AND observation_namespace IS NULL
            WHEN 'month' THEN observation_year IS NOT NULL AND observation_subperiod BETWEEN 1 AND 12 AND observation_instant IS NULL
                AND observation_date IS NULL AND observation_ordinal IS NULL AND observation_namespace IS NULL
            WHEN 'quarter' THEN observation_year IS NOT NULL AND observation_subperiod BETWEEN 1 AND 4 AND observation_instant IS NULL
                AND observation_date IS NULL AND observation_ordinal IS NULL AND observation_namespace IS NULL
            WHEN 'year' THEN observation_year IS NOT NULL AND observation_subperiod IS NULL AND observation_instant IS NULL
                AND observation_date IS NULL AND observation_ordinal IS NULL AND observation_namespace IS NULL
            WHEN 'ordinal' THEN observation_ordinal IS NOT NULL AND market_data_observability_namespace_nonblank(observation_namespace)
                AND observation_instant IS NULL
                AND observation_date IS NULL AND observation_year IS NULL AND observation_subperiod IS NULL
            ELSE observation_instant IS NULL AND observation_date IS NULL AND observation_year IS NULL AND observation_subperiod IS NULL
                AND observation_ordinal IS NULL AND observation_namespace IS NULL AND observation_published_at IS NULL
        END, false)
    );
CREATE INDEX IF NOT EXISTS mdo_source_checks_latest_idx
    ON market_data_observability_source_checks (dataset_key, source_key, checked_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS market_data_observability_ingestion_attempts (
    id BIGSERIAL PRIMARY KEY,
    dataset_key TEXT NOT NULL CONSTRAINT mdo_ingestion_attempts_dataset_key
        CHECK (dataset_key ~ '^[a-z0-9][a-z0-9._-]*$' AND length(dataset_key) <= 128),
    source_key TEXT NOT NULL CONSTRAINT mdo_ingestion_attempts_source_key
        CHECK (source_key ~ '^[a-z0-9][a-z0-9._-]*$' AND length(source_key) <= 128),
    started_at TIMESTAMPTZ NOT NULL,
    source_check_id BIGINT,  -- optional; when set, the check must belong to the same dataset and source
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),  -- audit only
    CONSTRAINT mdo_ingestion_attempts_source_check_fk FOREIGN KEY (source_check_id, dataset_key, source_key)
        REFERENCES market_data_observability_source_checks (id, dataset_key, source_key),
    CONSTRAINT mdo_ingestion_attempts_started_key UNIQUE (id, started_at)  -- target of the results' composite link
);
CREATE INDEX IF NOT EXISTS mdo_ingestion_attempts_pair_idx
    ON market_data_observability_ingestion_attempts (dataset_key, source_key, started_at DESC);

CREATE TABLE IF NOT EXISTS market_data_observability_ingestion_results (
    attempt_id BIGINT PRIMARY KEY,  -- at most one terminal result per attempt
    attempt_started_at TIMESTAMPTZ NOT NULL,  -- copied from the attempt and pinned to it by the composite foreign key
    finished_at TIMESTAMPTZ NOT NULL,
    outcome TEXT NOT NULL CONSTRAINT mdo_ingestion_results_outcome CHECK (outcome IN ('success', 'error')),
    error_code TEXT CONSTRAINT mdo_ingestion_results_error_code
        CHECK (error_code ~ '^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$' AND length(error_code) <= 64),
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),  -- audit only
    CONSTRAINT mdo_ingestion_results_attempt_fk FOREIGN KEY (attempt_id, attempt_started_at)
        REFERENCES market_data_observability_ingestion_attempts (id, started_at),
    CONSTRAINT mdo_ingestion_results_order CHECK (finished_at >= attempt_started_at),
    CONSTRAINT mdo_ingestion_results_outcome_shape CHECK (
        (outcome = 'success' AND error_code IS NULL) OR (outcome = 'error' AND error_code IS NOT NULL)
    )
);

-- Persist only finite values in Python's reconstructible domain: DATE years 1..9999, TIMESTAMPTZ absolute UTC instants
-- 0001-01-01 00:00:00+00 through 9999-12-31 23:59:59.999999+00 (inclusive). Explicit offsets avoid session-timezone defaults.
-- Audit columns are included because raw ledger/view readers can expose them too. NULL remains legal only where the table
-- already permits it. Replacing named checks also converges already-existing 018 tables without rebuilding or deleting rows.
DO $$
DECLARE
    spec record;
    constraint_name text;
    lower_bound text;
    upper_bound text;
BEGIN
    FOR spec IN SELECT * FROM (VALUES
        ('market_data_observability_source_checks', 'checks', 'checked_at', false),
        ('market_data_observability_source_checks', 'checks', 'observation_instant', false),
        ('market_data_observability_source_checks', 'checks', 'observation_date', true),
        ('market_data_observability_source_checks', 'checks', 'observation_published_at', false),
        ('market_data_observability_source_checks', 'checks', 'recorded_at', false),
        ('market_data_observability_ingestion_attempts', 'attempts', 'started_at', false),
        ('market_data_observability_ingestion_attempts', 'attempts', 'recorded_at', false),
        ('market_data_observability_ingestion_results', 'results', 'attempt_started_at', false),
        ('market_data_observability_ingestion_results', 'results', 'finished_at', false),
        ('market_data_observability_ingestion_results', 'results', 'recorded_at', false)
    ) AS domains(table_name, short_name, column_name, is_date) LOOP
        constraint_name := 'mdo_' || spec.short_name || '_' || spec.column_name || '_domain';
        lower_bound := CASE WHEN spec.is_date THEN 'DATE ''0001-01-01'''
                            ELSE 'TIMESTAMPTZ ''0001-01-01 00:00:00+00''' END;
        upper_bound := CASE WHEN spec.is_date THEN 'DATE ''9999-12-31'''
                            ELSE 'TIMESTAMPTZ ''9999-12-31 23:59:59.999999+00''' END;
        EXECUTE format('ALTER TABLE %I DROP CONSTRAINT IF EXISTS %I, ADD CONSTRAINT %I CHECK '
                       '(%I IS NULL OR (isfinite(%I) AND %I >= %s AND %I <= %s))',
                       spec.table_name, constraint_name, constraint_name, spec.column_name, spec.column_name,
                       spec.column_name, lower_bound, spec.column_name, upper_bound);
    END LOOP;
END
$$;

-- ------------------------------------------------------------------------------------------------ insert-only (every role)
CREATE OR REPLACE FUNCTION market_data_observability_reject_change() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION '% on % is not allowed: market data observability evidence is insert-only', TG_OP, TG_TABLE_NAME
        USING ERRCODE = 'integrity_constraint_violation';
END;
$$ LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp;

DO $$
DECLARE
    t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['market_data_observability_source_checks', 'market_data_observability_ingestion_attempts',
                             'market_data_observability_ingestion_results'] LOOP
        EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I', t || '_immutable', t);
        EXECUTE format('CREATE TRIGGER %I BEFORE UPDATE OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION market_data_observability_reject_change()',
                       t || '_immutable', t);
        EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I', t || '_no_truncate', t);
        EXECUTE format('CREATE TRIGGER %I BEFORE TRUNCATE ON %I FOR EACH STATEMENT EXECUTE FUNCTION market_data_observability_reject_change()',
                       t || '_no_truncate', t);
    END LOOP;
END
$$;

-- ---------------------------------------------------------------------------------------------- latest source check per pair
CREATE OR REPLACE VIEW market_data_observability_latest_source_checks AS
SELECT DISTINCT ON (dataset_key, source_key)
       id, dataset_key, source_key, checked_at, state, observation_kind, observation_instant, observation_date, observation_year,
       observation_subperiod, observation_ordinal, observation_namespace, observation_published_at, error_code, recorded_at
FROM market_data_observability_source_checks
ORDER BY dataset_key, source_key, checked_at DESC, id DESC;

-- ------------------------------------------------------------------------------------ application-role grants (own objects only)
DO $$
DECLARE
    app_role text := COALESCE(NULLIF(current_setting('zm.app_role', true), ''), 'zm_terminal_app');
    sch text := current_schema();
    rel text;
BEGIN
    IF app_role = current_user THEN
        RAISE EXCEPTION 'the application role must differ from the admin role running this script (%)', app_role;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = app_role) THEN
        RAISE EXCEPTION 'application role % does not exist: apply db/init/015_application_role.sql first', app_role;
    END IF;
    FOREACH rel IN ARRAY ARRAY['market_data_observability_source_checks', 'market_data_observability_ingestion_attempts',
                               'market_data_observability_ingestion_results'] LOOP
        EXECUTE format('REVOKE ALL ON %I.%I FROM %I', sch, rel, app_role);
        EXECUTE format('GRANT SELECT, INSERT ON %I.%I TO %I', sch, rel, app_role);
    END LOOP;
    EXECUTE format('REVOKE ALL ON %I.market_data_observability_latest_source_checks FROM %I', sch, app_role);
    EXECUTE format('GRANT SELECT ON %I.market_data_observability_latest_source_checks TO %I', sch, app_role);
    FOREACH rel IN ARRAY ARRAY['market_data_observability_source_checks_id_seq', 'market_data_observability_ingestion_attempts_id_seq'] LOOP
        EXECUTE format('REVOKE ALL ON SEQUENCE %I.%I FROM %I', sch, rel, app_role);
        EXECUTE format('GRANT USAGE, SELECT ON SEQUENCE %I.%I TO %I', sch, rel, app_role);
    END LOOP;
END
$$;
