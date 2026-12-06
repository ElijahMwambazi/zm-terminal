# Market data observability ledger

Status: storage foundation only. Migration `db/init/018_market_data_observability.sql`, adapter `apps/api/app/services/data_observability.py`,
tests `apps/api/tests/test_data_observability.py` (offline) and `test_data_observability_db.py` / `test_application_role_privileges.py`
(disposable PostgreSQL). Producers: the manual IMF Copper importer (section 20) and the manual Bitstamp BTC/USD daily importer (section 21). No other job,
and no API or UI, uses it yet.

## 1. Purpose

The freshness contract (`docs/design/market-data-freshness.md`) decides freshness from inputs. Until now nothing persisted those
inputs. This ledger keeps operational **evidence** for each dataset and source:

- when the source was checked and what the check established;
- which source observation the check reported as the latest;
- when ingestion was attempted;
- whether each attempt finished successfully or with an error;
- from these, the last attempt time and the last successful ingestion time.

## 2. Evidence, not freshness

The ledger records what happened. It never records what that means. No table, column or view holds `FRESH`, `LATEST_PUBLISHED`,
`MARKET_CLOSED`, `STALE`, `UPDATE_MISSED` or `UNAVAILABLE`. Freshness stays a deterministic, derived decision:

```
evaluate_freshness(policy, DatasetState(latest persisted observation, ingestion timestamps), latest SourceCheck, now=...)
```

The ledger supplies the `SourceCheck` and the two ingestion timestamps. The persisted market observations, the `FreshnessPolicy` and
`now` come from elsewhere. There is no `dataset_health`, `dataset_freshness` or `current_status` table.

## 3. Stable dataset and source keys

Every event is keyed by `(dataset_key, source_key)`. Both are stable internal identifiers, not display labels, for example
`fx.usdzmw` + `boz` or `oil.brent.monthly` + `world_bank_pink_sheet`. No keys are registered in this slice.

| Grammar | Pattern | Max length |
|---|---|---|
| dataset_key, source_key | `^[a-z0-9][a-z0-9._-]*$` | 128 |

This grammar rejects empty strings, whitespace, upper case, URLs (`:` and `/`), punctuation-led keys and human-readable labels.
The same pattern and length are enforced by `validate_key` in Python and by CHECK constraints in SQL. An offline test asserts that
the two copies stay identical.

Pairs are never merged. Latest checks and ingestion timestamps are per pair, so two providers of one dataset are two independent
streams of evidence. Choosing between providers is future work.

## 4. Source-check ledger

`market_data_observability_source_checks` holds one row per **completed** source check:

| Column | Meaning |
|---|---|
| `id` | ledger id (BIGSERIAL); the tie-breaker for equal `checked_at` |
| `dataset_key`, `source_key` | the pair |
| `checked_at` | when the check ran, supplied by the caller (TIMESTAMPTZ) |
| `state` | `success`, `no_publication` or `error` |
| `observation_*` | the source's latest observation identity, on success only (section 7) |
| `observation_published_at` | the source's publication time for it, when known |
| `error_code` | a machine-readable code, on error only (section 13) |
| `recorded_at` | database audit time; never used as check recency |

Each call to `record_source_check` is a new event. Two identical checks at different times are two rows; that is intended.

## 5. NEVER_CHECKED is absence

`NEVER_CHECKED` means no check has ever completed. A row would mean a check happened, so the state cannot be stored: the CHECK
constraint allows only the three completed states, and `record_source_check` refuses `NEVER_CHECKED`. When a pair has no rows,
`fetch_latest_source_check` returns `SourceCheck(SourceCheckState.NEVER_CHECKED)`. It never invents an event.

## 6. Source-check state invariants

Enforced by `mdo_source_checks_state_shape` in SQL and by `source_check_row` in Python:

| state | observation | error_code |
|---|---|---|
| `success` | required | must be NULL |
| `no_publication` | must be NULL, published_at included | must be NULL |
| `error` | must be NULL, published_at included | required |

`SourceCheck` from `data_freshness.py` already requires an observation for exactly the SUCCESS state. The ledger adds the error-code
rule, because `SourceCheck` carries no error code.

## 7. ObservationId persistence

Identities are stored in typed columns, never as one serialized string. There is exactly one mapping, `_KEY_COLUMNS` in the adapter,
used by both `encode_observation` and `decode_observation`:

| kind | populated columns | constraint |
|---|---|---|
| `instant` | `observation_instant` (TIMESTAMPTZ, written as UTC) | |
| `date` | `observation_date` (DATE) | |
| `month` | `observation_year`, `observation_subperiod` | subperiod 1..12 |
| `quarter` | `observation_year`, `observation_subperiod` | subperiod 1..4 |
| `year` | `observation_year` | |
| `ordinal` | `observation_ordinal` (BIGINT), `observation_namespace` | namespace is nonblank under Python `str.strip()` semantics |

- `observation_year` is limited to 1..9999, Python's `MINYEAR..MAXYEAR`.
- BIGINT is exactly the contract's signed ordinal range, -2^63..2^63-1.
- Every column outside the kind must be NULL. `mdo_source_checks_observation_shape` checks this.
- The CASE is wrapped in `COALESCE(..., false)`, because a CHECK that evaluates to NULL passes. Without it, a month with a NULL
  subperiod would be accepted.

Decoding validates the complete observation representation before rebuilding the identity through `ObservationId(...)`. All unused
identity fields must be NULL; a NULL kind requires every observation field, including publication time, to be NULL. Missing columns,
contradictory fields and naive/non-datetime timestamp values fail rather than being discarded or assigned a machine-local timezone.
The representation is fixed-width: every observation column must be present, unused ones as explicit NULL. Presence is judged by
the mapping's keys, never by indexing, so a default-producing mapping (`defaultdict`, a custom mapping) cannot hide a missing column and
is never mutated by the decoder.

**Namespace blankness** uses `market_data_observability_namespace_nonblank(TEXT)`, an immutable SQL helper with a pinned search path.
It trims an explicit set of 29 characters: U+0009–000D, U+001C–001F, U+0020, U+0085, U+00A0, U+1680, U+2000–200A, U+2028,
U+2029, U+202F, U+205F and U+3000. This set matches Python's whitespace trimming in the supported runtime; tests enumerate the entire
Python Unicode range to expose future drift. PostgreSQL locale and `[:space:]` are not used. Non-ASCII letters and non-whitespace
characters remain legal, and namespace text is preserved exactly rather than normalized.

**Instants** keep the foundation's absolute-UTC semantics. `ObservationId` normalizes to UTC, `observation_published_at` is written
as UTC, and both are converted back to UTC on read, whatever the session time zone is. Equivalent offsets of one instant therefore
reconstruct the same identity. The two DST-fold readings of one wall-clock time remain distinct instants, one hour apart.

### 7a. Persisted temporal domain and migration convergence

Every DATE/TIMESTAMPTZ column in the three tables, including audit times and the copied attempt start, has a validated database CHECK:

- DATE: finite, from `0001-01-01` through `9999-12-31`, inclusive.
- TIMESTAMPTZ: finite absolute instants from `0001-01-01 00:00:00+00` through `9999-12-31 23:59:59.999999+00`, inclusive.

The timestamp bounds have explicit UTC offsets; database session timezone does not change the domain. Infinities, BC values and
finite values outside these bounds are rejected even by direct SQL. These are representation bounds, not a freshness or future-time
policy. Raw SQL boundary read tests use a UTC session. Adapter transactions that read timestamps explicitly use transaction-local
UTC result rendering: otherwise a valid extreme UTC instant could render as year 0/10000 in a local session calendar before psycopg
can decode it. The caller's session timezone is restored afterwards; tests cover the lower boundary with New York and the upper
boundary with Lusaka session settings.

Re-running 018 replaces the named observation-shape and temporal-domain checks on existing tables, rather than relying on
`CREATE TABLE IF NOT EXISTS`. It validates existing evidence without rebuilding tables or deleting rows. Existing invalid evidence
fails the migration transaction; the migration never silently repairs or removes it. Apply the script in one transaction as documented
in its header. Tests recreate the original constraint contract, preserve valid evidence across convergence and repeat application,
and verify failure without deletion if old invalid evidence exists.

## 8. Latest-check ordering

The latest check of a pair is the one with the largest `checked_at`, ties broken by the larger `id`, i.e.
`ORDER BY checked_at DESC, id DESC`. A row inserted later but with an older `checked_at` does not become the latest.
`recorded_at`, the insertion time, is never used for recency.

The read-only view `market_data_observability_latest_source_checks` (`DISTINCT ON (dataset_key, source_key)` with that ordering, not
materialized) is the single definition, and `fetch_latest_source_check` reads it. An index on
`(dataset_key, source_key, checked_at DESC, id DESC)` supports it.

## 9. Ingestion attempt and result are separate

A source check and a database ingestion are different events. A source can be checked without ingesting anything, and an ingestion
can run from evidence that is already local. They are therefore separate tables, linked only optionally.

Attempt and result are also separate from each other, as an append-only two-stage lifecycle:

- `market_data_observability_ingestion_attempts`: `id`, `dataset_key`, `source_key`, `started_at`, optional `source_check_id`,
  `recorded_at`. Written **before** persistence work starts.
- `market_data_observability_ingestion_results`: `attempt_id` (the primary key, so at most one result per attempt),
  `attempt_started_at`, `finished_at`, `outcome`, `error_code`, `recorded_at`. Written after the attempt ends.

No row is ever updated to change a status. An attempt without a result stays visible. No UPDATE privilege is needed anywhere.

**Linking an attempt to a check** uses a composite foreign key `(source_check_id, dataset_key, source_key)` that references
`UNIQUE (id, dataset_key, source_key)` on the checks. A check of another dataset or source cannot be linked. With
`source_check_id` NULL the foreign key does not apply (MATCH SIMPLE), so the link stays optional.

## 10. Open attempts

An attempt with no result is **open**: unfinished, or its process died. In this slice an open attempt is not an error, not stale and
not timed out. There is no watchdog and no timeout. The ledger keeps `started_at` so that a future operational policy can decide
what an old open attempt means.

## 11. Terminal results

Outcomes are only `success` and `error`.

- `success` includes a successful no-op, where the store was already current and no rows were needed. It carries no error code.
- `error` requires an error code.

The order rule is `finished_at >= started_at`. The database enforces it without a trigger:

- the result row copies the attempt's start into `attempt_started_at`;
- a composite foreign key `(attempt_id, attempt_started_at)` → `UNIQUE (id, started_at)` pins that copy to the real start;
- the CHECK `finished_at >= attempt_started_at` then applies.

`finish_ingestion_attempt` reads the start in the same transaction, refuses an earlier finish and refuses an unknown attempt.

**Duplicates and conflicts** follow the Bank FX store convention:

- The first result is inserted. The function returns `True`.
- An identical repeat (same `finished_at` instant, outcome and error code) is a no-op. The function returns `False`.
- Any different second result raises `ObservabilityConflictError`, whether it changes success to error or the reverse, the error
  code, or the finish time. Nothing is written.
- The primary key still blocks a second row from a writer that bypasses the adapter.

Driver-returned start and finish timestamps are normalized to UTC before ordering or replay equality checks. Idempotency compares
absolute instants, independent of PostgreSQL session timezone or a DST fold; a different absolute instant still conflicts even when
the local wall-clock representation is identical.

## 12. Last attempt and last success

`fetch_ingestion_timestamps(dataset_key, source_key)` returns `IngestionTimestamps(last_attempt_at, last_success_at)`, the future
inputs for `DatasetState.last_ingestion_attempt_at` and `last_ingestion_success_at`. They are not wired into any dataset yet.

- `last_attempt_at` is the latest `started_at` of any attempt of the pair, including open and failed ones.
- `last_success_at` is the latest `finished_at` of a `success` result of the pair, by finish time rather than attempt order.

A failed attempt or an open attempt never replaces an earlier success.

## 13. Error-code policy

Error codes are bounded, machine-readable, dot-separated lowercase segments:

| Pattern | Max length |
|---|---|
| `^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$` | 64 |

Examples are `network.timeout`, `source.http_error`, `parse.invalid_layout` and `store.conflict`. The grammar is enforced in Python
and SQL, and both copies are tested to be identical. No global vocabulary is fixed yet. Error codes are never used to infer
freshness.

## 14. No raw failure details

There is no column for messages, stack traces, response bodies, HTML or JSON payloads, credentials, connection strings, URLs, bank
names or rates, or document contents. The error-code grammar itself rejects free text: spaces, `:`, `/`, `<`, `{` and upper case all
fail. Conflict and contract errors name only ids, keys and outcomes.

## 15. Immutability

Every observability table is insert-only for **every** role, including the admin role during ordinary DML. The pattern is the same
as Bank FX's:

- a row trigger `<table>_immutable` (BEFORE UPDATE OR DELETE) raises `integrity_constraint_violation`;
- a statement trigger `<table>_no_truncate` (BEFORE TRUNCATE) raises the same.

The trigger function `market_data_observability_reject_change()` pins `search_path = pg_catalog, pg_temp`. Schema changes remain a
deliberate admin migration.

## 16. Application-role privileges

| Object | Application role |
|---|---|
| the three tables | SELECT, INSERT |
| `market_data_observability_latest_source_checks` | SELECT |
| the two id sequences | USAGE, SELECT (the repository's sequence convention; no UPDATE, so no `setval`) |

The role never has UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER, column grants or ownership. The admin role owns every object.

- **Clean install.** 015 runs before 018, so 018 grants its own objects to the existing role. It fails closed if the role is missing
  or equals the admin role. It touches no other object's grants.
- **Convergence.** 015 now treats `market_data_observability_*` like `energy_*` and `bank_fx_*` (SELECT, INSERT). Re-running 015
  after 018 never reopens its generic legacy `SELECT, INSERT, UPDATE` grant, and repairs any drifted grant on these tables.

## 17. Relationship to `data_freshness.py`

`data_freshness.py` stays the domain contract, and the ledger is its persistence adapter. The adapter imports `SourceCheckState`,
`IdentityKind`, `ObservationId`, `Observation` and `SourceCheck`, and defines no parallel version of them. It adds only what the ledger
itself needs:

- the key and error-code grammars;
- `IngestionOutcome` (success / error);
- `IngestionTimestamps`;
- `ObservabilityContractError` and `ObservabilityConflictError`.

Python API:

- `record_source_check(dataset_key, source_key, check, *, error_code=None) -> id`
- `fetch_latest_source_check(dataset_key, source_key) -> SourceCheck` (`NEVER_CHECKED` when there are no rows)
- `start_ingestion_attempt(dataset_key, source_key, *, started_at, source_check_id=None) -> attempt id`
- `finish_ingestion_attempt(attempt_id, *, finished_at, outcome, error_code=None) -> bool` (True when inserted, False on an identical replay)
- `fetch_ingestion_timestamps(dataset_key, source_key) -> IngestionTimestamps`
- `encode_observation` / `decode_observation`, `validate_key`, `validate_error_code`

Conventions:

- Every function takes an optional `engine`.
- Every write is one transaction that touches only observability tables. A partially encoded check cannot be stored, because encoding
  and validation finish before the transaction opens.
- Event times are caller-supplied and must be timezone-aware. Nothing reads a clock.
- SQL is SQLAlchemy Core `text()` with schema-qualified `public.*` relations.

## 18. Why freshness is not persisted

A stored freshness value goes stale the moment time passes or a policy changes. It would also duplicate a decision the contract
already makes, from inputs that would then have two sources of truth. Keeping only evidence means any future reader can recompute
freshness for any `now` and any policy, and `UPDATE_MISSED` stays something `evaluate_freshness` computes from a newer
source observation, never a stored outcome.

## 19. Not implemented

- integration of the remaining jobs (only the IMF Copper and Bitstamp BTC/USD daily importers write to the ledger; sections 20-21)
- provider polling
- automatic ingestion
- scheduling
- dataset-health API
- frontend status
- freshness persistence
- alerting
- open-attempt timeout policy
- retention/pruning
- dataset/source key registry and per-dataset freshness policies

## 20. First producer: IMF Copper

`apps/api/app/jobs/backfill_copper.py` (manual, `python -m app.jobs.backfill_copper`) is the first job that writes the ledger. Tests:
`apps/api/tests/test_copper_observability.py` (offline) and `test_copper_observability_db.py` (all migrations, real application-role login).

**Keys.** `OBSERVABILITY_DATASET_KEY = "copper.monthly"`, `OBSERVABILITY_SOURCE_KEY = "imf.pcps"`, constants beside the job. They are part
of the persistence identity and never depend on the requested range. There is no registry yet.

**Why Copper can state the source's latest observation.** The job makes one request for the complete IMF PCPS series
`G001.PCOPP.USD.M` and parses all of it strictly. After parsing it knows the newest month the source publishes, so a SUCCESS check
records `Observation(ObservationId.month(Y, M), published_at=None)` for the series' last month. That is the source's latest month,
**not** the requested start, end or newest selected month: a request for 2026-01..2026-02 against a series ending 2026-05 records
2026-05. `published_at` is NULL because the adapter exposes no trusted publication time. Nothing is derived from retrieval time,
headers, insertion time or the period. (Bank FX is not a producer: its importer checks one requested date and cannot establish the
source's overall latest observation.)

**Source check.** `checked_at` is read from the event clock only after the response passed strict parsing, so an HTTP 200 alone is
never a SUCCESS. Failures record an ERROR check, then re-raise the original exception for the CLI:

| failure | error code |
|---|---|
| `httpx.HTTPError` (transport or status) | `source.http_error` |
| `ImfCopperError` (redirect, content type, size, JSON, series contract) | `source.invalid_response` |

A reversed explicit range (`--from` after `--to`) is rejected before the request: no check happened, so nothing is recorded. A range
error found only after parsing (start before the first month, end after the latest, omitted end with start after the latest) is a
user/range error, not a source error. The SUCCESS check stays, and no attempt is started. A valid range containing no published month
records the SUCCESS check and starts no attempt, because no persistence begins.

**Write order.** Each step is its own transaction, run off the event loop with `asyncio.to_thread`:

```
source check (SUCCESS) -> ingestion attempt (linked to that check id) -> Copper store transaction -> terminal result
```

- The attempt is recorded **before** `save_copper_months` starts, under the same pair. The composite foreign key enforces the link.
- A successful save, including a no-op where every month is already present, finishes the attempt `success`.
- `CopperConflictError` finishes it `error` / `store.conflict`. Any other store exception finishes it `error` / `store.error`. The
  original exception is then re-raised. The Copper store's own all-or-nothing rollback is unchanged.

**Ledger failures fail closed.**

- If the SUCCESS check or the attempt cannot be recorded, the Copper store is never called.
- If the save succeeded but the terminal result cannot be recorded, the job fails and does not report success. The Copper rows may
  already be committed, and the attempt stays **open**.
- If recording a terminal or source ERROR fails, the ledger exception propagates, chained to the original failure.
- Nothing is cleaned up or deleted. An open attempt is truthful evidence that no terminal result was recorded.
- A rerun records a new check and a new attempt, finds the rows already present, and finishes `success`.

**Separate transactions.** The Copper store and the ledger are deliberately **not** one transaction. The ordering above and the
append-only open-attempt state are the recovery evidence when a process stops between steps.

**Dry run.** `--dry-run` may fetch and validate the IMF series but writes **no** evidence and opens no database connection. The ledger
records non-dry-run operational imports only.

**Event clock.** `run_import(..., now=None, clock=None)`:

- `now` stays the Copper `retrieved_at` provenance, as before.
- `clock` supplies `checked_at`, `started_at` and `finished_at`, each read when its event happens.
- When only `now` is supplied, the clock returns that fixed instant, for deterministic legacy calls. Otherwise it is the system UTC
  clock.
- The ledger service itself still reads no clock.

**CLI.** Output is unchanged: counts only, no check or attempt ids.

**No freshness yet.** Copper produces persistent freshness **inputs**, but nothing consumes them: there is no Copper
`FreshnessPolicy`, `evaluate_freshness` is not called, and the API's `COPPER_STALE_AFTER_MONTHS` / `stale` heuristic is unchanged.

## 21. Second producer: Bitstamp BTC/USD daily

`apps/api/app/jobs/backfill_btc.py` (manual, `python -m app.jobs.backfill_btc`) imports completed daily candles. Tests:
`apps/api/tests/test_btc_observability.py` (offline, including the adapter hardening) and `test_btc_observability_db.py` (all migrations,
real application-role login). The live ticker (`get_bitstamp_btc_quote`, the `/btc` routes) records nothing.

**Keys.** `OBSERVABILITY_DATASET_KEY = "btc.usd.daily"`, `OBSERVABILITY_SOURCE_KEY = "bitstamp.ohlc"`, constants beside the job, never
derived from the range, pages, dates or URLs.

**How it differs from Copper.** Copper gets the whole series in one response. BTC pages forward from `--from` with `start` + `limit`,
never `end`, until the newest completed UTC day implied by `now`. For a given `now` that day is the UTC day before `now`'s UTC day.

**Why a successful fetch ends on that day.** `fetch_daily_candles` loops while the next requested start is at or before the newest
completed day.

- Candle opens are UTC-midnight aligned and pages may not overlap, so the loop only exits once the last candle is on or after that day.
- Any candle at or after today's midnight is refused as a current candle.
- An empty page before that day fails closed.
- So a successful non-empty return always ends exactly on the newest completed UTC day.

The SUCCESS check therefore records `Observation(ObservationId.day(candles[-1].candle_open_at.date()), published_at=None)`. It is a
DATE identity, the calendar observation day; the UTC-midnight instant is only the candle's storage timestamp.

`--to` filters locally **after** the check: it narrows what is stored, never what the check says. For example, with
`--from 2026-01-01 --to 2026-01-02` and `now` = 2026-01-06 06:00 UTC, the job stores 01-01..01-02 and records latest = 2026-01-05.
Bitstamp exposes no trusted publication time, so `published_at` is NULL; nothing is derived from the candle midnight, retrieval
time or `now`.

**Source check timing and errors.**

- `checked_at` is read only after the **whole** pagination succeeded and every page validated. A failure on page 3 is one ERROR check,
  never an earlier SUCCESS.
- `httpx.HTTPError` on any page → `source.http_error`.
- `BitstampError` → `source.invalid_response`. This covers pair, envelope, candle, ordering, overlap and incomplete pagination
  failures, a non-JSON content type, malformed JSON and an out-of-range timestamp.
- The original exception is re-raised for the CLI.
- `NO_PUBLICATION` is not used: the adapter cannot tell a confirmed non-publication from an incomplete or invalid response.

**Adapter hardening done with this producer.** Source-controlled failures that used to escape as built-in exceptions now raise
`BitstampError`, each at its own call:

- decoding the JSON body (`JSONDecodeError`, `UnicodeDecodeError`, deep-nesting `RecursionError`) → `Invalid JSON response`;
- converting a grammar-valid 12-digit timestamp beyond datetime's range (`ValueError` / `OverflowError` / `OSError`) →
  `Out-of-range timestamp for …`.

The live route already mapped `ValueError` (a superclass of `BitstampError`) to 502, so its behaviour is unchanged.

**No request, no check.** A reversed range fails before any request. A `--from` after the newest completed day returns `pages=0`
without a request. In both cases nothing is recorded: no SUCCESS without an observation and no invented NO_PUBLICATION. A successful
fetch whose `--to` window holds no candle (Bitstamp days are never fabricated) records the SUCCESS check and starts no attempt.

**Write order, failures, transactions.** Same as Copper, section 20:

```
source check (SUCCESS) -> attempt (linked) -> BTC store transaction -> terminal result
```

- Every database call runs through `asyncio.to_thread`.
- A successful save, including a no-op, is `success`.
- `BtcConflictError` → `store.conflict`. Any other store exception → `store.error`. The original is re-raised, and the store's atomic
  rollback is unchanged.
- A failed SUCCESS check or attempt write stops before the store.
- A failed terminal write fails the job and leaves the attempt open, possibly after the rows committed. A failed terminal or source
  ERROR write propagates chained to the original failure.
- Nothing is compensated. A rerun records a new check and attempt and finishes as a successful no-op.
- The BTC store and the ledger are separate transactions.

**Dry run.** It may make every Bitstamp request, validate and count, but writes no evidence and opens no database connection, for
valid and invalid sources alike.

**Event clock.** `run_import(..., now=None, clock=None)`:

- `now` keeps its meaning: it defines the newest completed UTC day, drives source validation, and is the stored `retrieved_at`.
- `clock` supplies `checked_at`, `started_at` and `finished_at`. It is `now` when only `now` is given, otherwise the system UTC clock
  read at each event.

**CLI.** stdout counts and safe stderr are unchanged; no ids or ledger state are printed. **No freshness yet**: no BTC
`FreshnessPolicy`, no `evaluate_freshness`, and `BTC_STALE_AFTER_SECONDS` / `is_btc_stale` are unchanged. Bitstamp rights stay
local/internal and `review_required`.
