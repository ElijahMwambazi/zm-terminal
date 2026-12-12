# Market data observability ledger

Status: storage foundation only. Migration `db/init/018_market_data_observability.sql`, adapter `apps/api/app/services/data_observability.py`,
tests `apps/api/tests/test_data_observability.py` (offline) and `test_data_observability_db.py` / `test_application_role_privileges.py`
(disposable PostgreSQL). Producers: the manual IMF Copper importer (section 20), the manual Bitstamp BTC/USD daily importer (section 21), the manual
World Bank Oil Brent/WTI monthly importer (section 22), the manual ERB fuel archive importer (section 23) and the manual Ministry of
Agriculture market-bulletin importer (section 24). No other job, and no API
or UI, uses it yet.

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

- integration of the remaining jobs (only the IMF Copper, Bitstamp BTC/USD daily, World Bank Oil, ERB fuel archive and Ministry
  agriculture bulletin importers write to the ledger; sections 20-24)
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

## 22. Third producer: World Bank Oil benchmarks

`apps/api/app/jobs/backfill_oil.py` (manual, `python -m app.jobs.backfill_oil`) imports Brent and WTI monthly averages from the
World Bank Pink Sheet workbook. Tests: `apps/api/tests/test_oil_observability.py` (offline, including the parser hardening) and
`test_oil_observability_db.py` (all migrations, real application-role login).

**Keys.** `OBSERVABILITY_DATASET_KEY = "oil.benchmarks.monthly"`, `OBSERVABILITY_SOURCE_KEY = "worldbank.pink_sheet"`, constants beside
the job, never derived from the range, a benchmark, the workbook URL or its release.

**A third source shape.** Copper is one series with one latest month, and BTC pages to the newest completed day. Oil is one publication
(a workbook) carrying several benchmark series. The importer makes one source check, parses one workbook and stores the selection in one
atomic Oil transaction, so the pair describes the **combined** Brent/WTI import:

- one source check per run, never one per benchmark;
- at most one ingestion attempt, never two attempts invented for one store transaction.

Per-benchmark dataset health is later work built on coverage or series-specific state.

**Source latest is not benchmark coverage.** The SUCCESS check records the newest month in which Brent **or** WTI actually publishes a
value: `max(p.period_start for p in book.observations)`, as `ObservationId.month(...)`.

- `book.last_month` is the newest workbook **row**. A row in which both benchmarks hold the "…" marker is not an observation, so
  with 2026M10 Brent "…" / WTI "…" and 2026M09 published, the check records MONTH 2026-09, not 2026-10.
- One benchmark missing in the newest row (Brent published and WTI "…", or the reverse) still records that month as SUCCESS. The
  missing cell remains coverage information; it never turns the source check into ERROR.
- `--from`/`--to` narrow only what is stored. With `--from 2026-01 --to 2026-03` against a workbook publishing through 2026-10,
  the job stores 2026-01..2026-03 and records MONTH 2026-10.
- A workbook in which neither tracked benchmark publishes anything is refused by `parse_workbook` (`WorldBankOilError`, so
  `source.invalid_response`). For a historical benchmark workbook that is a contract failure, not a `NO_PUBLICATION`, and a SUCCESS
  is never recorded without an observation.

**Publication date versus `published_at`.** The workbook's trusted "Updated on November 03, 2026" is a **date**, with no time and no
time zone. It stays exactly where it was: `publication_date` provenance in Oil storage. It is **not** promoted to the observability
`published_at`, which the freshness contract defines as a timezone-aware instant. Inventing UTC or Lusaka midnight would claim a
precision the source does not give, so `published_at` is NULL. This is a deliberate, precision-preserving choice.

**When SUCCESS is recorded.** Only after all of these succeeded, with `checked_at` read after the complete strict parse:

1. the discovery page request;
2. workbook-link discovery and URL validation;
3. the workbook download, including any validated redirect;
4. the download safety checks (media type, size cap, ZIP magic);
5. the complete strict parse (layout, publication date, month keys, cells);
6. establishing at least one published tracked observation.

A successful page or XLSX response alone is never SUCCESS.

**Errors.** `NO_PUBLICATION` is not used. Each case below re-raises the original for the CLI.

- `httpx.HTTPError` (transport, timeout, status and other HTTP-client failures) during discovery, a redirect or the download →
  `source.http_error`.
- `WorldBankOilError` → `source.invalid_response`. This covers URL, discovery, redirect, media, size, magic, decode, layout,
  publication-date, month-key and value failures, and the all-missing workbook.
- A redirect target that the adapter cannot resolve or validate (for example `Location: https://[` or `//[`) is normalized to
  `WorldBankOilError("Unexpected World Bank URL")`, so `source.invalid_response`. Some malformed `Location` headers are refused by
  httpx itself while it reads the response, before the adapter sees them. Those arrive as an httpx protocol error, so they remain
  `source.http_error`.
- Neither starts an attempt or touches Oil storage.

**Parser hardening done with this producer.** Demonstrated source-controlled escapes now raise `WorldBankOilError` at their own call.
The parser is not wrapped in a broad `except`.

- A grammar-valid month key outside the calendar (`0000M01`; `9999M12`, whose period end falls in year 10000): `ValueError` →
  "Month outside the supported calendar range".
- An integer cell too large for a float (openpyxl reads a long digit string as a Python `int`): `OverflowError` → "Unexpected price
  precision or magnitude".
- A workbook with no published Brent or WTI cell, previously accepted with zero observations → "No published Brent or WTI
  observations".
- Worksheet cells that openpyxl's read-only mode decodes lazily, while rows are iterated rather than at `load_workbook`: for
  example `<v>not-a-number</v>` in a numeric cell, an integer longer than Python's 4300-digit conversion limit, a bad shared-string
  index, a bad date or cell reference, or broken worksheet XML. Each raised `ValueError`, `IndexError` or `ParseError`, and is now
  "Workbook could not be read". Row materialization sits inside the workbook-decoding boundary and the workbook is always closed.
  Semantic validation (title, header, units, months, publication date, cells) stays outside that boundary.
- An unresolvable redirect target (`urljoin`) and a URL that `urlsplit` rejects (malformed brackets) → "Unexpected World Bank
  URL", without the URL.

Malformed publication dates and other cell types were already `WorldBankOilError`, and corrupt XLSX still reads as "Workbook could
not be read" without library internals.

**Range errors.**

- A reversed explicit range fails before any request, with no check.
- A range found invalid only after the parse (start after the newest workbook month, or outside the workbook) keeps the SUCCESS
  check, raises `BackfillError` and starts no attempt. A caller error is not a source error.
- A valid range holding only "…" cells records the SUCCESS check, with no attempt and no store. Counts are unchanged.

**Write order, failures, transactions.** As in sections 20-21:

```
source check (SUCCESS) -> attempt (linked) -> Oil store transaction -> terminal result
```

- Every database call runs through `asyncio.to_thread`.
- Success, including a no-op rerun, is `success`.
- `OilConflictError` → `store.conflict`; any other store exception → `store.error`. The original is re-raised, and the store's atomic
  rollback is unchanged. No price reaches the ledger.
- A failed SUCCESS check or attempt write stops before the store.
- A failed terminal write fails the job and leaves the attempt open, possibly after the rows committed. A failed terminal or source
  ERROR write propagates chained to the original failure.
- Nothing is compensated. A rerun records a new check and attempt and finishes as a successful no-op.
- The four records are separate transactions.

**Dry run.** It still discovers, downloads, validates, parses fully, validates the range and counts. It writes no evidence, reads no
ledger and opens no database connection, for valid and invalid sources alike.

**Event clock.** `run_import(..., now=None, clock=None)`:

- `now` keeps its meaning: the stored `retrieved_at`, and its date is the parser's `today` bound for "Updated on".
- `clock` supplies `checked_at`, `started_at` and `finished_at`. It is `now` when only `now` is given, otherwise the aware system UTC
  clock read at each event.

**CLI.** stdout fields (`months_requested`, `selected`, `not_published`, `inserted`, `already_present`) and safe stderr are
unchanged; no ids or ledger state are printed.

**No freshness yet.** No Oil `FreshnessPolicy` and no `evaluate_freshness`. `OIL_STALE_AFTER_MONTHS` and the Oil API's `stale`
are unchanged, and derived `OIL ZM` is untouched; derived propagation is a later slice. World Bank rights are unchanged: public
redistribution or commercial deployment remains subject to the existing review.

## 23. Fourth producer: ERB fuel archive

`apps/api/app/jobs/backfill_fuel.py` (manual, `python -m app.jobs.backfill_fuel`) imports ERB's official "Pump and Wholesale Prices" XLSX
archive, found through ERB's WordPress media API. Tests: `apps/api/tests/test_fuel_observability.py` (offline, including the adapter
hardening) and `test_fuel_observability_db.py` (all migrations, real application-role login).

**Keys.** `OBSERVABILITY_DATASET_KEY = "fuel.prices.monthly"`, `OBSERVABILITY_SOURCE_KEY = "erb.pump_wholesale_archive"`, constants beside
the job. They are never derived from the range, a product, retail/wholesale, the archive URL, the media id or the WordPress date.

**A collection with cell-level quality.** One archive holds retail and wholesale prices for several products, and individual cells may
be missing, unusable or ambiguous while the archive is still valid. The importer fetches and parses one archive and stores the selection
in one atomic Fuel transaction. So the pair describes the **combined** retail/wholesale import:

- one source check per run;
- at most one ingestion attempt, never one per product or price type.

**Source health is not cell quality.** Keep these separate:

- The parser's counters (`missing_cells`, `hidden_precision_cells`, `invalid_value_cells`, `ambiguous_duplicate_cells`) are data
  quality and coverage. They are reported unchanged and never turn the source check into ERROR.
- A cell the parser cannot use (junk, non-finite, non-positive, too large for a float, hidden precision) is counted and omitted, as
  before.
- A product-month with competing observations is ambiguous and omitted, as before.

**Source latest: newest usable month.** After the complete parse, the SUCCESS check records
`max(r.effective_date for r in rows)` as `ObservationId.month(...)`.

- MONTH, not DATE: Fuel storage keys a pricing month by its first day (`effective_date`), but the logical observation is the
  month. 2026-10-01 means "October 2026 prices", not an event on the 1st.
- Rows are the usable observations that survive the verified parser rules. A worksheet row whose tracked cells are all missing,
  rejected or ambiguous is not an observation: with September usable and October entirely unusable, the check records MONTH 2026-09.
- A partially covered latest month (Petrol valid; Diesel missing; another cell invalid, hidden or ambiguous) still records that month.
- `--from`/`--to` narrow only what is stored. A request for 2026-01..2026-03 against an archive usable through 2026-10 stores
  January to March and records MONTH 2026-10.
- An archive with **no** usable observation, whether header-only or every cell unusable, raises `FuelArchiveError` after the full
  parse, so `source.invalid_response`. The importer enforces this; `parse_workbook` keeps its low-level semantics. For a historical
  archive this is a contract failure, not a `NO_PUBLICATION`, and SUCCESS is never recorded without an observation.

**`published_at` is NULL.** The media item's WordPress `date` is upload metadata, not an established publication instant for the
prices. It is used only to choose the newest archive. Nothing is fabricated from it, the month start, retrieval time, `checked_at`
or the filename.

**When SUCCESS is recorded.** Only after all of these succeeded, with `checked_at` read afterwards:

1. the media request;
2. selecting the archive from validated candidates;
3. the archive download;
4. the ZIP safety checks;
5. the embedded-XLSX checks;
6. the complete parse;
7. at least one usable observation.

An HTTP 200 alone is never SUCCESS.

**Errors.** `NO_PUBLICATION` is not used. Each case re-raises the original for the CLI, and neither starts an attempt or touches Fuel
storage.

- `httpx.HTTPError` (media or archive request) → `source.http_error`.
- `FuelArchiveError` → `source.invalid_response`.

**Adapter hardening done with this producer.** Each demonstrated escape is fixed at its own call:

- Media-listing JSON decoding: `JSONDecodeError`, `UnicodeDecodeError` and deep-nesting `RecursionError` → "Unexpected media listing".
- `_is_erb_url`: an unparseable URL (`https://[`) made `urlsplit` raise `ValueError` and broke the whole listing. It is now "not the
  ERB host": skipped like any foreign URL, never chosen, and the error never echoes it. The host check stays strict: https, exact
  netloc, no port or userinfo.
- Media-date selection: candidates were ranked by `str(item["date"])`, so a missing (`"None"`), non-ISO or non-string date silently
  beat the real newest archive. A candidate's date must now be a valid WordPress `YYYY-MM-DDTHH:MM:SS` datetime, otherwise
  "Unexpected media listing date" (fail closed). Valid dates are compared as datetimes, which matches their former string order.
  If the newest validated datetime belongs to two or more **distinct** archive URLs, the choice would depend on listing order, so the
  fetch fails closed with "Ambiguous newest ERB fuel archive" (no URL in the message) before either archive is downloaded. Repeated
  entries for the exact same URL and date are harmless and select that URL.
- `normalize_price`: an integer too large for a float raised `OverflowError` out of `parse_workbook`. It is now a counted invalid
  cell, not a whole-archive failure.
- Archive member decoding: encrypted members, unsupported compression and corrupt deflate or bzip2 streams raised `RuntimeError`,
  `NotImplementedError`, `OSError` or `zlib.error`. They are now "Archive could not be read".
- ZIP metadata: a member name flagged UTF-8 but holding invalid UTF-8 raised `UnicodeDecodeError` while zipfile read the directory.
  This happened in the outer archive and in the embedded XLSX's own ZIP (the decompression-bomb guard opens it). It is now "Archive
  could not be read" for the outer archive and "Workbook could not be read" for the embedded XLSX, without the name. Valid Unicode
  member names are unaffected.
- Both are `source.invalid_response`, never `source.http_error`.
- The workbook is closed after parsing, on success and on a layout failure. Semantic validation is not inside a library catch.

The parser loads in full (not read-only) mode, so malformed worksheet XML already failed inside `load_workbook` as "Workbook could not
be read". That was reproduced and is now pinned by tests.

**Range errors are caller errors.** `start > end` and `end > today` fail before any request: no check, no attempt, no store. A valid
range holding no usable row records the SUCCESS check, with no attempt and no store.

**Write order, failures, transactions.** As in sections 20-22:

```
source check (SUCCESS) -> attempt (linked) -> Fuel store transaction -> terminal result
```

- Every database call runs through `asyncio.to_thread`.
- Success, including a no-op rerun, is `success`.
- `FuelConflictError` → `store.conflict`; any other store exception → `store.error`. The original is re-raised, and the store's
  whole-transaction rollback is unchanged. No price reaches the ledger.
- A failed SUCCESS check or attempt write stops before the store.
- A failed terminal write fails the job and leaves the attempt open, possibly after the rows committed. A failed terminal or source
  ERROR write propagates chained to the original failure.
- Nothing is compensated. A rerun records a new check and attempt and finishes as a successful no-op.
- The four records are separate transactions.

**Dry run.** It still lists media, downloads, validates, parses, counts and selects. It writes no evidence, reads no ledger and
acquires no database engine, for valid and invalid sources alike.

**Event clock.** `run_backfill(..., now=None, clock=None)`:

- `now` keeps its meaning: today for the range check, and the stored `retrieved_at`.
- `clock` supplies `checked_at`, `started_at` and `finished_at`. It is `now` when only `now` is given, otherwise the aware system UTC
  clock. It is passed through when the job opens its own HTTP client and re-enters.

**CLI.** stdout fields are unchanged; no ids or ledger state are printed. A malformed listing now prints the bounded "Unexpected
media listing" instead of the JSON decoder's message.

**Not covered.** The monthly build-ups and press-statement PDF importer (`backfill_fuel_buildups.py`) is a different source shape:
multiple monthly PDFs, missing documents, OCR, reconciliation and requested-month discovery. It needs its own observability design
and writes nothing to the ledger. **No freshness yet**: no Fuel `FreshnessPolicy`, no `evaluate_freshness`; the fuel API and the
view's newest-month note are unchanged.

## 24. Fifth producer: Ministry agriculture bulletins

`apps/api/app/jobs/backfill_agriculture.py` (manual, `python -m app.jobs.backfill_agriculture`) imports national-average maize and soya
bean prices from the Ministry of Agriculture (Department of Agribusiness and Marketing) monthly market-information bulletins, found
through the Ministry's WordPress media API. Tests: `apps/api/tests/test_agriculture_observability.py` (offline, real locally generated
PDFs, including the adapter hardening) and `test_agriculture_observability_db.py` (all migrations, real application-role login).

**Keys.** `OBSERVABILITY_DATASET_KEY = "agriculture.maize_soya.monthly"`, `OBSERVABILITY_SOURCE_KEY = "moa.market_bulletins"`, constants
beside the job. They are never derived from the range, a commodity, a bulletin URL, a publication date, a search term or a title.

**A discovered collection.** Unlike sections 20-23, the source is a set of documents: both media searches ("market bulletin",
"market") are read completely and merged, every relevant official PDF is downloaded and classified (supported Layout B, unsupported layout, or invalid),
supported bulletins are parsed strictly, and the same logical observation published by several bulletins is reconciled. One complete
discovery/import run is one source lifecycle:

- one source check per run;
- at most one ingestion attempt; never one per commodity or per bulletin.

**Complete discovery.** Each search is paginated (`per_page=100`, `orderby=id&order=asc`, up to `MAX_MEDIA_PAGES = 20`). WordPress
order alone never proves completeness, so a listing is accepted only if:

- every page carries numeric `X-WP-Total` and `X-WP-TotalPages`, with `TotalPages = ceil(Total / 100)`;
- every page reports the same pair (a listing that changes mid-crawl is refused);
- each page holds exactly the item count those imply (no short, empty-early or overfull page);
- every item has a positive integer `id`, strictly increasing across the whole search (no repeated, reordered or shifted page).

A listing claiming more than 20 pages is refused after its first page, never truncated. Any violation is `AgricultureSourceError`
(`source.invalid_response`); a page the server refuses (`rest_post_invalid_page_number`) is `source.http_error`.

**Relevance is separate from layout support.** A candidate must be an official PDF (below) whose title or file name says
"bulletin", or names a `<Month> <YYYY> to <Month> <YYYY>` reporting range (the verified Layout B upload is
`April-2025-to-January-2026-final.docx.pdf`, without the word). "market" alone is not enough, so an "Agricultural Market Assessment"
report is ignored instead of becoming `source.unsupported_layout`. A redesigned bulletin is still found by its name, whatever its
layout. This is a heuristic from the known uploads (research: `docs/research/zambia-agriculture-sources.md`): a genuine bulletin
named with neither marker would be missed, and an unrelated document called a bulletin, or an unrelated report named by a
`<Month> <YYYY> to <Month> <YYYY>` range, would be classified (and could raise `source.unsupported_layout`).

**Duplicate media entries.** Entries are grouped by URL across both searches before any decision, so the outcome never depends on
search or listing order:

- a URL is relevant if any of its entries is relevant; its title is then the smallest relevant title;
- every entry of a relevant URL must carry the same valid upload timestamp (to the second). Different timestamps are
  inconsistent chronology: `source.invalid_response`, before any download or reconciliation;
- identical duplicates collapse.

**Official URLs, safety, scope and redirects.** Discovery classifies each media item in this order, and the URL path is never
consulted before authority and safety are settled, so a relevant official PDF cannot disappear because its path is damaged:

1. **MIME.** Only `application/pdf` media items are PDF candidates.
2. **Authority** (path syntax not consulted). A URL points at the Ministry only with scheme `https` and an authority that is
   exactly `www.agriculture.gov.zm` or `agriculture.gov.zm` (case-insensitive): no userinfo, no port (not even `:443`), no
   malformed port or host, no other host. Anything else (foreign hosts, unparseable authorities such as `https://[`) is
   **excluded**: it is not Ministry evidence.
3. **Relevance** (above), from title and file name, grouped by URL across both searches. An unrelated document is **ignored**,
   whatever its URL looks like.
4. **Safety**, for relevant official candidates. The URL must use only RFC 3986 characters with valid `%` escapes, httpx (the
   parser that fetches it) must accept it and agree on the official authority, and the literal path and the path httpx would
   actually request (escapes decoded, dot segments removed) must agree on the upload-PDF scope. A JSON listing can decode to a
   control character (`\u0000`, DEL, tab), a lone surrogate (`\ud800`), a space, a C1 or non-ASCII character anywhere in the
   path, including inside `.pdf` or the `/wp-content/uploads/` prefix, and `%2Epdf`, `wp-content%2Fuploads` or
   `uploads/../..` make the two path views disagree. Any of these is **unsafe**: the importer cannot evaluate the candidate,
   and it may be the newest bulletin or carry conflicting evidence, whatever its upload date. Discovery fails the collection
   with `AgricultureSourceError` (`source.invalid_response`) before any download. Every relevant candidate is checked before
   the duplicate-date rule, so the outcome is independent of listing and search order. The URL is never repaired, re-encoded
   or requested.
5. **Scope.** A safe, structurally valid official URL whose path is not under `/wp-content/uploads/` ending `.pdf` (another
   directory, `.docx`, `.pdf.html`) is **excluded** as out of scope. Only upload PDFs are bulletins.

`fetch_pdf` independently refuses any URL that is not a safe official upload PDF in this sense before making a request. A
non-official `MOA_MEDIA_URL` setting is a configuration error (`RuntimeError`) raised before
any request; it records nothing. Every media and PDF request passes `follow_redirects=False`, which overrides an injected client
configured to follow redirects. A 3xx therefore raises `HTTPStatusError` (`source.http_error`), and no redirect destination,
foreign or official, is fetched.

**Future observations.** Every observation from every supported bulletin must fall in or before the current UTC calendar month
(the month of `now` converted to UTC, the same rule as the `--to` check; a naive `now` is taken as UTC). The instant
2026-11-30T22:30Z is November whether it is supplied as `Z` or as 2026-12-01T00:30+02:00. A later one is `AgricultureSourceError` (`source.invalid_response`). It is
checked over the whole collection, before reconciliation, latest selection or the range filter, so a historical request cannot
hide it.

**Source latest: newest reconciled usable month.** After reconciliation the SUCCESS check records
`max(row.period_start for row in unique.values())` as `ObservationId.month(...)`.

- MONTH, not DATE: each row is a monthly national average (`period_start`..`period_end` spans the calendar month); the logical
  observation is the month, not its first day.
- It comes from usable rows only, never from the requested `--to`, the media date, the newest file name, the publication date
  alone or retrieval time.
- `--from`/`--to` narrow only what is stored: discovery and parsing always cover the whole collection first. A request for
  2025-04..2025-06 against a collection usable through 2026-01 stores April to June and records MONTH 2026-01.

**`published_at` is NULL.** The rows keep `publication_date` with `publication_date_source = media_upload`: date-level provenance
from the WordPress upload date. It is not an established publication instant, so nothing is fabricated from it, the observation
month, `retrieved_at` or `checked_at`.

**Source evolution.** An old unsupported bulletin is coverage information; a new one means the importer may no longer understand
the current source. From the actual discovered collection, with each relevant bulletin's media date:

Upload order is a **conservative heuristic**, not publication chronology. The WordPress upload date is metadata: an older
bulletin re-uploaded later (or a supported bulletin uploaded after a newer redesigned one) can be misclassified. A re-uploaded
old-layout bulletin dated on or after the newest supported one fails the run as `source.unsupported_layout` even though nothing
changed; the opposite order can let an unsupported bulletin pass as historical. The bias is deliberately towards failing closed.
Upload dates never establish authoritative publication chronology, observation identity or `published_at`.

- An `UnsupportedLayoutError` bulletin dated **strictly before** the newest supported bulletin is historical coverage: counted in
  `documents_unsupported`, and the run may still be SUCCESS (the known older ZMK/MT layouts).
- An unsupported bulletin dated **on or after** the newest supported bulletin, the same date included, is unresolved content at the
  current source vintage. The run fails closed with `UnsupportedLayoutError`, recorded as ERROR `source.unsupported_layout`.
  Otherwise the previous successful month would keep looking current while the source had moved on.
- Relevant bulletins that are all unsupported: ERROR `source.unsupported_layout`.
- `source.unsupported_layout` is a code within the existing error-code grammar (section 13); the ledger and migration are unchanged.
  It separates "the source changed beyond importer support" from a malformed response.

**Collection failures.**

- Media discovery that succeeds but yields no relevant Ministry bulletin: for this historical collection that is a contract
  failure, `AgricultureSourceError`, so `source.invalid_response`. Never `NO_PUBLICATION`.
- Repeated observations across bulletins collapse when identical. Conflicting values raise `AgricultureSourceError`
  (`source.invalid_response`) before persistence; neither the newest nor the oldest publication is silently chosen.

**When SUCCESS is recorded.** Only after all of these succeeded, with `checked_at` read afterwards:

1. every page of both media searches;
2. payload and pagination validation (complete, consistent listings);
3. identification of the relevant official bulletin URLs;
4. publication-date validation, with consistent dates for duplicate entries;
5. the download of every relevant bulletin;
6. the classification of each document;
7. the complete parse of every supported document;
8. no observation after the current UTC month, and reconciliation of repeated observations;
9. no unresolved unsupported layout at or after the newest supported publication;
10. at least one usable observation.

An HTTP 200 from WordPress is never SUCCESS.

**Errors.** Each case re-raises the original for the CLI, and none starts an attempt or touches Agriculture storage.

- `httpx.HTTPError` (media search or bulletin download) → `source.http_error`.
- `UnsupportedLayoutError` from the source-evolution rule → `source.unsupported_layout`.
- Any other `AgricultureSourceError` (JSON, pagination, shape, item, date, conflicting upload dates, content type, size, PDF,
  text layer, period, future observation, structure, conflict, empty collection, a relevant official bulletin whose URL cannot
  be fetched safely) → `source.invalid_response`.

**Adapter hardening done with this producer.** Each demonstrated escape is fixed at its own call:

- Media JSON decoding: `JSONDecodeError`, `UnicodeDecodeError`, deep-nesting `RecursionError` and the integer-digit limit
  (a 5,000-digit number raises a plain `ValueError`) → "Ministry media API returned invalid JSON". Only that call is guarded;
  `httpx.HTTPError` is not caught there.
- `_official_pdf`: a malformed URL (`https://[`, `https://user@[`, `https://[zz]/...`) made `urlparse`/`.hostname` raise
  `ValueError` and broke the whole discovery. A malformed *authority* is now "not official": excluded like any foreign URL,
  never echoed. (A malformed *path* on an official authority is the safety step above: it fails the collection when the
  bulletin is relevant, wherever the damage sits.) The check stays
  strict: https, an official Ministry host, `/wp-content/uploads/`, `.pdf`.
- `_publication_date`: only the first ten characters were read, so an ISO week date (`2026-W21-3`, read as 2026-05-20), a basic
  date (`20260521`) or trailing junk was accepted and could reorder publications, which now matters for the source-evolution rule.
  The value must be a whole WordPress `YYYY-MM-DDTHH:MM:SS` datetime; only its calendar date is used.
- `_period`: day/month/year from the bulletin were passed straight to `date(...)`, so 31 February, day 00, year 0000 or day 32
  raised `ValueError`. They are now "Bulletin reporting period is not a valid calendar date".
- `_month_starts`: it computed the month after the last one, so a period ending in December 9999 raised `ValueError`. It now
  enumerates exactly the months in range, and the ten-month span is checked before any list is built. Such a period then parses
  and is rejected by the importer as a future observation.
- Probed and already bounded, so unchanged: huge or long-fraction numeric tokens stay exact `Decimal` (no float); malformed,
  truncated, empty and text-less PDFs were already `AgricultureSourceError` from `extract_pdf_text`.

**Range errors are caller errors.** `start > end` and `end` after the current month fail before any request: no check, no attempt,
no store. A valid range holding no usable row records the SUCCESS check, with no attempt and no store.

**Write order, failures, transactions.** As in sections 20-23:

```
source check (SUCCESS) -> attempt (linked) -> Agriculture store transaction -> terminal result
```

- Every database call runs through `asyncio.to_thread`.
- Success, including a no-op rerun, is `success`.
- `AgricultureConflictError` → `store.conflict`; any other store exception → `store.error`. The original is re-raised, and the
  store's whole-transaction rollback is unchanged. No price or URL reaches the ledger.
- A failed SUCCESS check or attempt write stops before the store.
- A failed terminal write fails the job and leaves the attempt open, possibly after the rows committed. A failed terminal or source
  ERROR write propagates chained to the original failure.
- Nothing is compensated. A rerun records a new check and attempt and finishes as a successful no-op; the old attempt stays open.
- The four records are separate transactions.

**Dry run.** It still searches, discovers, downloads, classifies, parses, reconciles, applies the source-evolution rule, counts and
selects. It writes no evidence, reads no ledger and acquires no database engine, for valid, invalid and unsupported-current sources.

**Event clock.** `run_backfill(..., now=None, clock=None)`, as in section 23: `now` is today for the range check and the stored
`retrieved_at`; `clock` supplies `checked_at`, `started_at` and `finished_at` (fixed `now` when only `now` is given, otherwise the
aware system UTC clock) and is passed through when the job opens its own HTTP client.

**CLI.** stdout fields are unchanged; no ids, ledger state, prices or document text are printed. stderr stays the bounded adapter
message (a malformed media listing now prints "Ministry media API returned invalid JSON" instead of `JSONDecodeError`).

**No freshness yet**: no Agriculture `FreshnessPolicy`, no `evaluate_freshness`; the Agriculture API and its stale UI behavior are
unchanged.
