# Market data freshness: shared contract (foundation)

Status: **foundation only.** A pure, provider-neutral evaluator and its vocabulary (`apps/api/app/services/data_freshness.py`,
tests in `apps/api/tests/test_data_freshness.py`). No existing dataset uses it yet, and nothing here performs HTTP, database,
filesystem or scheduler work.

## 1. Purpose

ZM Terminal has strong per-source parsers and append-only storage, but each dataset decides "stale" its own way (section 16).
This contract gives later Market Data Reliability work one vocabulary and one deterministic decision procedure, so a future
dataset-health view can say *why* a dataset is or is not current, without fabricating expectations about provider schedules.

## 2. Scope

In this slice: coverage state, source-check state, freshness vocabulary, observation identity, cadence/policy, a pure evaluator,
structured reasons, and tests. Out of scope (section 19): persistence, APIs, UI, scheduling, polling, ingestion and migrating any
existing dataset.

## 3. Coverage

`Coverage.IMPLEMENTED` / `Coverage.NOT_IMPLEMENTED`. A dataset ZM Terminal does not implement is reported as
`NOT_IMPLEMENTED` with **no freshness value** (`freshness=None`, reason `not_implemented`). It is never `UNAVAILABLE`, and it
cannot carry persisted observations.

## 4. Source-check state

The result of the most recent check of the upstream source, performed elsewhere (nothing here contacts a source):

| state | meaning | carries |
|---|---|---|
| `NEVER_CHECKED` | no check has been performed | no check time, no observation |
| `SUCCESS` | the source answered validly and reported its latest observation | check time **and** that observation |
| `NO_PUBLICATION` | the source answered validly and has no publication | check time only |
| `ERROR` | network, protocol, parser or source failure | check time only: nothing about the source's content is known |

`ERROR` and `NO_PUBLICATION` are never merged: a failure to read the source is not evidence that the source is empty.

## 5. Freshness vocabulary

`FRESH`, `LATEST_PUBLISHED`, `MARKET_CLOSED`, `STALE`, `UPDATE_MISSED`, `UNAVAILABLE`. When no claim can be made, the result has
`freshness=None` and a reason; the evaluator never picks a status just to fill the field.

## 6. Decision rules (precedence; first match wins)

0. **Validate every input** before any decision (section 6a). A violation raises `FreshnessContractError`; no positive result
   (`FRESH`, `LATEST_PUBLISHED`, `UPDATE_MISSED`, `MARKET_CLOSED`, `UNAVAILABLE`) and no coverage result can precede it.
1. Coverage `NOT_IMPLEMENTED` -> no freshness (`not_implemented`).
2. Nothing persisted:
   - `SUCCESS` check (it reported an observation) -> `UPDATE_MISSED` (`source_has_unpersisted_observation`);
   - **current** `NO_PUBLICATION` check -> `UNAVAILABLE` (`source_no_publication`);
   - `ERROR`, `NEVER_CHECKED`, or an expired `NO_PUBLICATION` check -> no freshness (`no_observation_source_error`,
     `no_observation_never_checked`, `no_observation_check_expired`).
3. `SUCCESS` check (current **or expired**) whose observation is newer than the persisted one -> `UPDATE_MISSED`
   (`source_has_newer_observation`).
4. **Current** `SUCCESS` check whose observation is older than the persisted one -> no freshness
   (`source_older_than_persisted`): the source currently reports something older than the store; the contradiction is surfaced,
   not resolved. An **expired** older-source check falls through to step 6 (section 7a).
5. **Current** `SUCCESS` check, equal observations, publication-based cadence -> `LATEST_PUBLISHED` (`source_confirms_latest`).
   An expired equal check also falls through.
6. `TRADING_SESSION` with an explicit closed session: `MARKET_CLOSED` if the latest completed session is held
   (`market_closed_latest_session_held`), else `STALE` (`market_closed_latest_session_missing`).
7. The persisted observation's own age under the policy:
   - INSTANT identity with `fresh_within`: `FRESH` / `STALE` (`within_age_window` / `beyond_age_window`), boundary inclusive;
   - period identity with `max_period_lag`: `FRESH` / `STALE` (`within_period_lag` / `beyond_period_lag`);
   - no applicable age policy -> no freshness (`no_age_policy`).

A check is **current** when it is `SUCCESS` or `NO_PUBLICATION` and `now - checked_at <= source_check_valid_for` (inclusive,
absolute time). Whether current or not, the check's state, time and observation are always reported in the result.

### 6a. Validation order

All validity checks run first, in one phase, before the coverage gate and every decision branch:

- every timestamp is timezone-aware: `now`, observation instants, `published_at`, `checked_at`, ingestion attempt and success;
- none is after `now` (absolute time): observation instant, publication time (of the persisted **and** the source observation),
  source check time, ingestion attempt and success times, and a supplied session's latest completed session;
- every identity (persisted, source, session) matches the policy's kind and namespace;
- no calendar period (DATE, MONTH, QUARTER, YEAR) is after the period containing `now` **in the policy's calendar timezone**.
  The current period is accepted. ORDINAL identities are source-specific orders, not calendar periods, and are never checked
  against the calendar.

"Not after `now`" is about `published_at > now` only. A publication released after the period it describes (October data
published in November) is normal and valid.

## 7. The `UPDATE_MISSED` proof requirement

`UPDATE_MISSED` is a factual claim, produced **only** when a `SUCCESS` check positively reported an observation strictly newer
than the latest persisted observation (or when nothing is persisted at all):

```text
source_check = SUCCESS  and  latest_source_observation > latest_persisted_observation   =>  UPDATE_MISSED
```

- Observation age alone never produces it: an old observation with no check, an `ERROR` check or a `NO_PUBLICATION` check is at
  most `STALE` (tested across monthly, continuous and session policies and all non-success check states).
- It does not depend on check recency: once the source is known to have published a newer observation than the one held, that
  stays true until ZM Terminal persists it. (Equality, by contrast, can go out of date; see section 8.)

### 7a. Expired source checks: an asymmetry

| expired `SUCCESS` check | what it proves | result |
|---|---|---|
| source observation **newer** than persisted | the source published at least one observation ZM Terminal does not hold | `UPDATE_MISSED`, `source_check_current=False` |
| source observation **older** than persisted | nothing about the present: the check predates data ingested since | falls through to session, age or period-lag rules |
| source observation **equal** to persisted | nothing about the present: the source may have published since | falls through to session, age or period-lag rules |

Only a **current** older-source check yields `source_older_than_persisted`. A historical check is never deleted, rewritten or
presented as current: its state, time and observation stay in the result.

## 8. `LATEST_PUBLISHED`

For publication-based cadences (everything except `CONTINUOUS` and `TRADING_SESSION`), a **current** `SUCCESS` check whose latest
observation equals the persisted one yields `LATEST_PUBLISHED`, however old the period is relative to today. December does not
manufacture an expected December (or November) observation: if the source confirms October is its newest, October is the latest
published. An expired confirmation falls back to the age rules; it is never extended silently. Live cadences never return
`LATEST_PUBLISHED`: a live quote equal to the source's is judged by its age.

## 9. `MARKET_CLOSED`

Only for `TRADING_SESSION` policies, and only from an explicit `MarketSession` input (`is_open`, `latest_completed_session`)
supplied by the caller; no calendar is built here. Passing a session with any other cadence is a contract error, so a
`CONTINUOUS` (BTC-like) source can never become `MARKET_CLOSED`, and neither can monthly, annual or irregular publications.

## 10. Observation identity

`ObservationId` describes what an observation is *of*: `INSTANT` (aware timestamp), `DATE`, `MONTH`, `QUARTER`, `YEAR`, or
`ORDINAL` (a source-specific ordered identity, such as a tender number, inside a named namespace). Identities are ordered only
against the same kind and namespace; anything else raises `FreshnessContractError`. The policy fixes one identity kind (and
namespace) per dataset, and both the persisted and source observations must match it.

**Construction invariants.** Identities are validated in `ObservationId.__post_init__`, so direct construction is exactly as safe
as the factory helpers, and every instance can be compared, formatted, used in period arithmetic and exposed in results:

| kind | key | namespace |
|---|---|---|
| INSTANT | one timezone-aware `datetime`, normalized to UTC at construction | none |
| DATE | one `date` (not a `datetime`) | none |
| MONTH | `(year, month)`: `int` year 1..9999, `int` month 1..12 | none |
| QUARTER | `(year, quarter)`: `int` year 1..9999, `int` quarter 1..4 | none |
| YEAR | `(year,)`: `int` 1..9999 | none |
| ORDINAL | `(rank,)`: a 64-bit `int` | required: non-empty, not whitespace-only |

Types are strict: `bool`, `float` (even `2026.0`) and `str` (`"2026"`) are rejected, never coerced. Wrong tuple shapes, missing
or extra members, a non-tuple key and a namespace on a non-ordinal kind are rejected.

**Absolute time.** All instant ordering and elapsed-time arithmetic use absolute UTC instants: instant identities are stored in
UTC, and observation age, source-check currency and every future-timestamp check convert to UTC first. A timezone's local
representation, including the DST fold, never changes ordering: `01:30` (fold 0) and `01:30` (fold 1) in America/New_York on
2026-11-01 are one hour apart, although Python compares such same-`tzinfo` datetimes as equal by wall clock. The same absolute
instant written with different offsets is one identity.

## 11. Timestamp semantics

Kept separate and never substituted for one another:

| field | meaning | used for |
|---|---|---|
| observation identity (`Observation.identity`) | the instant or period observed | ordering; INSTANT age |
| `Observation.observed_at` | the identity itself for INSTANT; **None** for periods (a monthly figure is not a market timestamp) | age of INSTANT observations |
| `Observation.published_at` | when the publisher released it, where known | carried only |
| `SourceCheck.checked_at` | when the source was checked | check currency only |
| `DatasetState.last_ingestion_attempt_at` / `last_ingestion_success_at` | ZM Terminal's own ingestion runs | carried only |

Tests prove that a recent publication, check or ingestion does not make an old observation fresh, and that an old ingestion
does not make a current observation stale. All timestamps must be aware, and future timestamps are rejected before any
decision (section 6a).

## 12. Cadence and policy

`Cadence`: `CONTINUOUS`, `TRADING_SESSION`, `BUSINESS_DAILY`, `DAILY`, `WEEKLY`, `MONTHLY`, `QUARTERLY`, `ANNUAL`, `IRREGULAR`,
`UNKNOWN`. Cadence is an **input** to evaluation, not a freshness status. `IRREGULAR` and `UNKNOWN` exist so a source whose
schedule is not defensibly established is never given a fake one: such a dataset can still be `LATEST_PUBLISHED` or
`UPDATE_MISSED` from a source check, and otherwise gets no age claim unless an explicit window is supplied.

`FreshnessPolicy` fields: `cadence`, `identity_kind`, `source_check_valid_for` (required), and optional `fresh_within` (INSTANT
only), `max_period_lag` (period kinds only), `timezone` (**required for every period kind**, forbidden otherwise),
`ordinal_namespace` (ORDINAL only, non-empty). Inconsistent combinations are rejected. A period policy without a calendar
timezone fails closed: the timezone decides both period lag and whether a period is in the future, and is never guessed from
the machine. The timezone is a `tzinfo` object supplied by the caller (for example the project's
`timezone(timedelta(hours=2))` Africa/Lusaka constant, or a `zoneinfo.ZoneInfo`), so the evaluator does no timezone-database
lookup of its own; the current period is the calendar date of `now` in that timezone.

## 13. Grace periods

`fresh_within`, `max_period_lag` and `source_check_valid_for` are policy inputs. They are ZM Terminal application choices, not
provider SLAs, and must not be described as SLAs unless a provider states one. The evaluator contains no thresholds of its own
and no provider schedules (no "World Bank publishes on day X"). Source-specific policies are configured in a later slice.

## 14. Source errors

`ERROR` stays visible in every result (`source_check_state`, `source_checked_at`, `source_check_current=False`) and never acts as
evidence: it cannot produce `UPDATE_MISSED`, `LATEST_PUBLISHED` or `UNAVAILABLE`. With a persisted observation, the age rules
still apply (so an old observation with a failing source is `STALE`); without one, the result has no freshness.

## 15. `UNAVAILABLE`

Narrow: nothing is persisted **and** a current, valid source check reported `NO_PUBLICATION`. It never means "not implemented"
(coverage), "the check failed" (`ERROR`), or "old" (`STALE`).

## 16. Relationship to current behaviour (not migrated in this slice)

| dataset | today | could later map to |
|---|---|---|
| BTC/USD (`bitstamp_btc.is_btc_stale`) | `stale` when the observation is older than 300 s (ZM Terminal heuristic); future observation fails | `CONTINUOUS`, INSTANT, `fresh_within=300 s` |
| BTC/ZMW (`btc_zmw`) | reports `btc_stale`, `fx_stale` and `derived_stale = btc_stale OR fx_stale` with ages | derived rule (section 17) over the BTC and FX results |
| BoZ USD/ZMW (`boz.is_stale`) | `stale` after 96 h; naive or future timestamps fail | INSTANT with `fresh_within=96 h`; cadence to be established |
| Copper (IMF PCPS) / Oil (World Bank) (`copper_store.is_stale`, `oil_store.is_stale`) | `stale` when the newest stored month is more than 2 months before the current Africa/Lusaka month (heuristic, labelled not an SLA) | `MONTHLY`, MONTH, `max_period_lag=2`, Lusaka; a source check would add `LATEST_PUBLISHED` / `UPDATE_MISSED` |
| COPPER ZM / OIL ZM | `stale` copied from the commodity month | derived rule |
| ERB fuel (web `archiveLags`) | UI notes when the latest stored month precedes the current Lusaka month | MONTH identity; schedule not established (`IRREGULAR`/`UNKNOWN` until it is) |
| Treasury bills (`boz_treasury`) | per-row `stale` after 21 days (heuristic: "roughly fortnightly"); `newer_rejected_tenders` marks fallbacks | DATE or ORDINAL identity; rejected-tender metadata stays source evidence |
| Government bonds | deliberately **no** stale flag (no defensible threshold) | `IRREGULAR`, no age policy: only a source check can establish a status |

These existing flags remain authoritative for their endpoints. Mapping is a later, per-dataset change with its own review.

## 17. Derived data

A derived value (BTC/ZMW, COPPER ZM, OIL ZM) has no independent freshness: it must take its status from its inputs. A later
combinator should evaluate each input with its own policy and derive the output from those results (for example: any input
without a freshness claim, `UNAVAILABLE` or `UPDATE_MISSED` makes the derived value at best not current; otherwise the weakest
input status wins), while reporting every input result, as `btc_zmw` already does with its separate BTC and FX states. Not
implemented here; the `FreshnessResult` structure is designed so such a combinator needs no new fields.

## 18. Application health is not dataset health

`/api/v1/health` (process is up) and `/api/v1/system` (API, database and OpenBB reachable) report **application** health.
"API healthy, database healthy, provider dependency healthy" does **not** imply that any market dataset is current. Dataset-level
health will be added separately by later Market Data Reliability slices; `/health` and `/system` are unchanged.

## 19. Not implemented

- observability persistence (no tables, no migrations)
- dataset-health API
- frontend health indicators
- scheduling (no cron or scheduler)
- automatic ingestion
- source polling (no HTTP calls)
- catch-up imports
- per-dataset policy configuration and migration of the existing BTC, FX, Copper, Oil, fuel and fixed-income flags
- the derived-freshness combinator (section 17)
- trading calendars (sessions are caller-supplied)
