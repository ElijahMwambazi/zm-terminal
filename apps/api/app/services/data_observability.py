"""PostgreSQL persistence adapter for market data observability EVIDENCE (migration 018). Design: docs/design/market-data-observability.md.

Records what happened, never what it means: completed source checks, ingestion attempts and their terminal results, keyed by a stable
(dataset_key, source_key) pair. Freshness is NOT computed or stored here: the read helpers return the inputs `data_freshness.evaluate_freshness`
takes (a `SourceCheck`, ingestion timestamps) and the caller supplies the policy and `now`. The domain types (SourceCheckState, IdentityKind,
ObservationId, Observation, SourceCheck) come from `data_freshness`; this module adds only what the ledger itself needs.

Rules:
  * NEVER_CHECKED is the absence of any check row; it is never written. `fetch_latest_source_check` reconstructs it when nothing exists.
  * Event times (checked_at, started_at, finished_at) are supplied by the caller and must be timezone-aware; nothing here reads a clock.
  * Failures are bounded machine-readable codes (ERROR_CODE_PATTERN); no messages, payloads, URLs or stack traces are accepted.
  * Every write is one transaction and touches only the observability tables. Every relation is schema-qualified (public.*).
  * A terminal result is recorded once per attempt: an identical replay is a no-op (returns False), any different result raises
    ObservabilityConflictError and nothing is written (the Bank FX store's conflict convention).
"""

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum

from sqlalchemy import text
from sqlalchemy.engine import Engine

from app.db import get_engine
from app.services.data_freshness import IdentityKind, Observation, ObservationId, SourceCheck, SourceCheckState

KEY_PATTERN = re.compile(r"[a-z0-9][a-z0-9._-]*")  # mirrored by the CHECK constraints of migration 018
KEY_MAX_LENGTH = 128
ERROR_CODE_PATTERN = re.compile(r"[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*")
ERROR_CODE_MAX_LENGTH = 64

PERSISTED_CHECK_STATES = frozenset({SourceCheckState.SUCCESS, SourceCheckState.NO_PUBLICATION, SourceCheckState.ERROR})

_TABLE_CHECKS = "public.market_data_observability_source_checks"
_VIEW_LATEST = "public.market_data_observability_latest_source_checks"
_TABLE_ATTEMPTS = "public.market_data_observability_ingestion_attempts"
_TABLE_RESULTS = "public.market_data_observability_ingestion_results"


class ObservabilityContractError(ValueError):
    """Input that the ledger refuses to record (bad key, bad error code, naive time, NEVER_CHECKED, unknown attempt, ...)."""


class ObservabilityConflictError(Exception):
    """A different terminal result already exists for the attempt. Names only the attempt id and outcomes, never payloads."""


class IngestionOutcome(StrEnum):
    """Terminal outcome of one ingestion attempt. SUCCESS includes a successful no-op (the store was already current)."""

    SUCCESS = "success"
    ERROR = "error"


@dataclass(frozen=True)
class IngestionTimestamps:
    """Inputs for DatasetState.last_ingestion_attempt_at / last_ingestion_success_at of one (dataset_key, source_key)."""

    last_attempt_at: datetime | None
    last_success_at: datetime | None


# --------------------------------------------------------------------------------------------------------------------- validation
def validate_key(value: object, name: str = "key") -> str:
    """A stable internal identifier: lowercase [a-z0-9][a-z0-9._-]*, at most 128 characters. Not a label, not a URL."""
    if type(value) is not str or len(value) > KEY_MAX_LENGTH or not KEY_PATTERN.fullmatch(value):
        raise ObservabilityContractError(f"{name} must match {KEY_PATTERN.pattern} with at most {KEY_MAX_LENGTH} characters")
    return value


def validate_error_code(value: object) -> str:
    """A bounded machine-readable code such as network.timeout or parse.invalid_layout (dot-separated lowercase segments)."""
    if type(value) is not str or len(value) > ERROR_CODE_MAX_LENGTH or not ERROR_CODE_PATTERN.fullmatch(value):
        raise ObservabilityContractError(f"error_code must match {ERROR_CODE_PATTERN.pattern} with at most {ERROR_CODE_MAX_LENGTH} characters")
    return value


def _aware_utc(value: object, name: str) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ObservabilityContractError(f"{name} must be a timezone-aware datetime")
    try:
        return value.astimezone(timezone.utc)
    except OverflowError as exc:
        raise ObservabilityContractError(f"{name} must be representable as a Python UTC datetime") from exc


def _optional_utc(value: datetime | None) -> datetime | None:
    return None if value is None else _aware_utc(value, "decoded timestamp")


def _utc_results(connection) -> None:
    # A valid extreme UTC instant could render as year 0/10000 in another session timezone before psycopg can decode it.
    # Keep timestamp result rendering UTC for this transaction only; the caller's session setting is restored afterwards.
    connection.execute(text("SET LOCAL TIME ZONE 'UTC'"))


def _strict_id(value: object, name: str) -> int:
    if type(value) is not int or value <= 0:
        raise ObservabilityContractError(f"{name} must be a positive int")
    return value


# ------------------------------------------------------------------------------------------------- Observation <-> columns (one map)
# The single authoritative mapping. Every identity kind lists the columns its key occupies, in key order; all other identity columns are NULL.
OBSERVATION_COLUMNS = ("observation_kind", "observation_instant", "observation_date", "observation_year", "observation_subperiod",
                       "observation_ordinal", "observation_namespace", "observation_published_at")
REQUIRED_OBSERVATION_COLUMNS = frozenset(OBSERVATION_COLUMNS)  # all present on decode, unused ones explicitly None
_KEY_COLUMNS = {
    IdentityKind.INSTANT: ("observation_instant",),
    IdentityKind.DATE: ("observation_date",),
    IdentityKind.MONTH: ("observation_year", "observation_subperiod"),
    IdentityKind.QUARTER: ("observation_year", "observation_subperiod"),
    IdentityKind.YEAR: ("observation_year",),
    IdentityKind.ORDINAL: ("observation_ordinal",),
}


def encode_observation(observation: Observation | None) -> dict:
    """Column values for an observation (all NULL for None). Instants and published_at are written as UTC instants."""
    row = dict.fromkeys(OBSERVATION_COLUMNS)
    if observation is None:
        return row
    if not isinstance(observation, Observation):
        raise ObservabilityContractError("latest observation must be an Observation")
    identity = observation.identity
    row["observation_kind"] = identity.kind.value
    for column, part in zip(_KEY_COLUMNS[identity.kind], identity.key, strict=True):
        row[column] = part  # INSTANT keys are already UTC (ObservationId normalizes them)
    row["observation_namespace"] = identity.namespace
    row["observation_published_at"] = _optional_utc(observation.published_at)
    return row


def decode_observation(row) -> Observation | None:
    """Validate the complete observation shape before rebuilding it through the shared domain constructors.

    The representation is fixed-width: every column in REQUIRED_OBSERVATION_COLUMNS must be PRESENT (unused ones explicitly None).
    Presence is decided by the mapping's keys(), never by indexing, so a mapping whose __getitem__ manufactures defaults (defaultdict,
    custom mappings) cannot hide a missing column, and the caller's mapping is never mutated by probing. Any object with keys() and
    __getitem__ works: dict, SQLAlchemy RowMapping, defaultdict, custom mappings."""
    try:
        present = set(row.keys())
    except (AttributeError, TypeError) as exc:
        raise ObservabilityContractError("observation representation must be a mapping") from exc
    missing = REQUIRED_OBSERVATION_COLUMNS - present
    if missing:
        raise ObservabilityContractError(f"observation representation is missing required columns: {sorted(missing)}")
    fields = {column: row[column] for column in OBSERVATION_COLUMNS}  # every key is known present: no default can be produced
    kind = fields["observation_kind"]
    if kind is None:
        if any(value is not None for value in fields.values()):
            raise ObservabilityContractError("an absent observation must have all observation columns NULL")
        return None
    try:
        identity_kind = IdentityKind(kind)
    except (TypeError, ValueError) as exc:
        raise ObservabilityContractError("observation representation has an unknown identity kind") from exc
    used = set(_KEY_COLUMNS[identity_kind])
    if identity_kind is IdentityKind.ORDINAL:
        used.add("observation_namespace")
    if any(fields[column] is not None for column in OBSERVATION_COLUMNS[1:-1] if column not in used):
        raise ObservabilityContractError("observation representation contains unrelated identity fields")
    key = tuple(fields[column] for column in _KEY_COLUMNS[identity_kind])
    identity = ObservationId(identity_kind, key, fields["observation_namespace"])
    return Observation(identity, _optional_utc(fields["observation_published_at"]))


# ----------------------------------------------------------------------------------------------------------------- source checks
def source_check_row(dataset_key: str, source_key: str, check: SourceCheck, error_code: str | None = None) -> dict:
    """Validated insert parameters for one completed check. NEVER_CHECKED is refused: it is the absence of rows, not an event."""
    validate_key(dataset_key, "dataset_key")
    validate_key(source_key, "source_key")
    if not isinstance(check, SourceCheck):
        raise ObservabilityContractError("check must be a SourceCheck")
    if check.state not in PERSISTED_CHECK_STATES:
        raise ObservabilityContractError(f"a {check.state} source check is not an event and is never recorded")
    if check.state is SourceCheckState.ERROR:
        validate_error_code(error_code)
    elif error_code is not None:
        raise ObservabilityContractError(f"only an error check carries an error_code, not {check.state}")
    return {"dataset_key": dataset_key, "source_key": source_key, "checked_at": _aware_utc(check.checked_at, "checked_at"),
            "state": check.state.value, "error_code": error_code, **encode_observation(check.latest_observation)}


def source_check_from_row(row) -> SourceCheck:
    state = SourceCheckState(row["state"])
    if state not in PERSISTED_CHECK_STATES:
        raise ObservabilityContractError(f"stored source check has non-event state {state}")
    return SourceCheck(state, _optional_utc(row["checked_at"]), decode_observation(row))


_CHECK_COLUMNS = ("dataset_key", "source_key", "checked_at", "state", "error_code") + OBSERVATION_COLUMNS


def record_source_check(dataset_key: str, source_key: str, check: SourceCheck, *, error_code: str | None = None,
                        engine: Engine | None = None) -> int:
    """Append one completed source check and return its ledger id. Every call is a new event (two identical checks are two rows)."""
    params = source_check_row(dataset_key, source_key, check, error_code)
    with (engine or get_engine()).begin() as connection:
        return connection.execute(text(
            f"INSERT INTO {_TABLE_CHECKS} ({', '.join(_CHECK_COLUMNS)}) VALUES ({', '.join(':' + c for c in _CHECK_COLUMNS)}) RETURNING id"
        ), params).scalar_one()


def fetch_latest_source_check(dataset_key: str, source_key: str, *, engine: Engine | None = None) -> SourceCheck:
    """The latest completed check by checked_at (ties: larger ledger id), or SourceCheck(NEVER_CHECKED) when there is none."""
    validate_key(dataset_key, "dataset_key")
    validate_key(source_key, "source_key")
    with (engine or get_engine()).connect() as connection:
        _utc_results(connection)
        row = connection.execute(text(
            f"SELECT checked_at, state, {', '.join(OBSERVATION_COLUMNS)} FROM {_VIEW_LATEST} "
            "WHERE dataset_key = :dataset_key AND source_key = :source_key"
        ), {"dataset_key": dataset_key, "source_key": source_key}).mappings().one_or_none()
    return SourceCheck(SourceCheckState.NEVER_CHECKED) if row is None else source_check_from_row(row)


# ----------------------------------------------------------------------------------------------------------------------- ingestion
def start_ingestion_attempt(dataset_key: str, source_key: str, *, started_at: datetime, source_check_id: int | None = None,
                            engine: Engine | None = None) -> int:
    """Append an attempt BEFORE persistence work starts and return its id. A linked check must belong to the same dataset and source
    (enforced by a composite foreign key; a mismatch raises the database's IntegrityError and nothing is written)."""
    validate_key(dataset_key, "dataset_key")
    validate_key(source_key, "source_key")
    if source_check_id is not None:
        _strict_id(source_check_id, "source_check_id")
    params = {"dataset_key": dataset_key, "source_key": source_key, "started_at": _aware_utc(started_at, "started_at"),
              "source_check_id": source_check_id}
    with (engine or get_engine()).begin() as connection:
        return connection.execute(text(
            f"INSERT INTO {_TABLE_ATTEMPTS} (dataset_key, source_key, started_at, source_check_id) "
            "VALUES (:dataset_key, :source_key, :started_at, :source_check_id) RETURNING id"
        ), params).scalar_one()


def ingestion_result_row(attempt_id: int, finished_at: datetime, outcome: IngestionOutcome, error_code: str | None) -> dict:
    _strict_id(attempt_id, "attempt_id")
    if not isinstance(outcome, IngestionOutcome):
        raise ObservabilityContractError("outcome must be an IngestionOutcome")
    if outcome is IngestionOutcome.ERROR:
        validate_error_code(error_code)
    elif error_code is not None:
        raise ObservabilityContractError("a successful ingestion carries no error_code")
    return {"attempt_id": attempt_id, "finished_at": _aware_utc(finished_at, "finished_at"), "outcome": outcome.value,
            "error_code": error_code}


def finish_ingestion_attempt(attempt_id: int, *, finished_at: datetime, outcome: IngestionOutcome, error_code: str | None = None,
                             engine: Engine | None = None) -> bool:
    """Record the attempt's terminal result. True when inserted; False when the identical result is already recorded. A different
    stored result raises ObservabilityConflictError; an unknown attempt or finished_at before started_at raises ObservabilityContractError."""
    params = ingestion_result_row(attempt_id, finished_at, outcome, error_code)
    with (engine or get_engine()).begin() as connection:
        _utc_results(connection)
        started_at = connection.execute(text(f"SELECT started_at FROM {_TABLE_ATTEMPTS} WHERE id = :id"), {"id": attempt_id}).scalar_one_or_none()
        if started_at is None:
            raise ObservabilityContractError(f"ingestion attempt {attempt_id} does not exist")
        started_at = _aware_utc(started_at, "attempt started_at")
        if params["finished_at"] < started_at:
            raise ObservabilityContractError(f"ingestion attempt {attempt_id} cannot finish before it started")
        inserted = connection.execute(text(
            f"INSERT INTO {_TABLE_RESULTS} (attempt_id, attempt_started_at, finished_at, outcome, error_code) "
            "VALUES (:attempt_id, :attempt_started_at, :finished_at, :outcome, :error_code) ON CONFLICT (attempt_id) DO NOTHING RETURNING attempt_id"
        ), {**params, "attempt_started_at": started_at}).scalar_one_or_none()
        if inserted is not None:
            return True
        stored = connection.execute(text(
            f"SELECT finished_at, outcome, error_code FROM {_TABLE_RESULTS} WHERE attempt_id = :id"), {"id": attempt_id}).one()
    if (_aware_utc(stored.finished_at, "stored finished_at"), stored.outcome, stored.error_code) != (
            params["finished_at"], params["outcome"], params["error_code"]):
        raise ObservabilityConflictError(
            f"ingestion attempt {attempt_id} already has a different terminal result ({stored.outcome}); requested {params['outcome']}")
    return False


def fetch_ingestion_timestamps(dataset_key: str, source_key: str, *, engine: Engine | None = None) -> IngestionTimestamps:
    """last_attempt_at: the latest started_at of any attempt (open, failed or successful). last_success_at: the latest finished_at of a
    SUCCESS result. A failure or an open attempt never replaces an earlier success."""
    validate_key(dataset_key, "dataset_key")
    validate_key(source_key, "source_key")
    with (engine or get_engine()).connect() as connection:
        _utc_results(connection)
        row = connection.execute(text(
            f"SELECT (SELECT max(a.started_at) FROM {_TABLE_ATTEMPTS} a WHERE a.dataset_key = :dataset_key AND a.source_key = :source_key) "
            "AS last_attempt_at, "
            f"(SELECT max(r.finished_at) FROM {_TABLE_RESULTS} r JOIN {_TABLE_ATTEMPTS} a ON a.id = r.attempt_id "
            "WHERE a.dataset_key = :dataset_key AND a.source_key = :source_key AND r.outcome = 'success') AS last_success_at"
        ), {"dataset_key": dataset_key, "source_key": source_key}).one()
    return IngestionTimestamps(_optional_utc(row.last_attempt_at), _optional_utc(row.last_success_at))
