"""Shared, provider-neutral market-data freshness contract (pure: no HTTP, database, filesystem, logging or wall clock).

Three concepts are modelled separately and never collapsed into one enum:

- Coverage: does ZM Terminal implement the dataset at all.
- Source-check state: what the most recent check of the upstream source established.
- Freshness: how current the latest persisted observation is, given the source check and an explicit policy.

`UPDATE_MISSED` is a factual claim. It is produced only when a SUCCESSFUL source check reported an observation that is strictly
newer than the latest persisted one (or when nothing is persisted at all). Observation age, a failed check or an absent check
never produce it. `LATEST_PUBLISHED` needs a current successful check whose latest observation equals the persisted one, for a
publication-based cadence. `MARKET_CLOSED` needs an explicit trading-session input for a TRADING_SESSION policy.

Every threshold (grace period, age window, check validity) is a policy input; none is a provider SLA and none is hardcoded here.
The caller supplies `now`. Design and decision rules: docs/design/market-data-freshness.md. Existing datasets are not migrated.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo
from enum import StrEnum


class FreshnessContractError(ValueError):
    """Inputs violate the contract (naive or future timestamps, incomparable identities, inconsistent policy or state)."""


class Coverage(StrEnum):
    IMPLEMENTED = "implemented"
    NOT_IMPLEMENTED = "not_implemented"


class SourceCheckState(StrEnum):
    NEVER_CHECKED = "never_checked"
    SUCCESS = "success"  # the source answered validly and reported its latest observation
    NO_PUBLICATION = "no_publication"  # the source answered validly and has no publication
    ERROR = "error"  # network, protocol, parser or source failure: nothing about the source's content is known


class Freshness(StrEnum):
    FRESH = "fresh"
    LATEST_PUBLISHED = "latest_published"
    MARKET_CLOSED = "market_closed"
    STALE = "stale"
    UPDATE_MISSED = "update_missed"
    UNAVAILABLE = "unavailable"


class Cadence(StrEnum):
    CONTINUOUS = "continuous"  # trades around the clock (BTC-like); never MARKET_CLOSED
    TRADING_SESSION = "trading_session"  # trades in sessions defined by an explicit calendar input
    BUSINESS_DAILY = "business_daily"
    DAILY = "daily"
    WEEKLY = "weekly"
    MONTHLY = "monthly"
    QUARTERLY = "quarterly"
    ANNUAL = "annual"
    IRREGULAR = "irregular"  # publishes, but on no defensibly established schedule
    UNKNOWN = "unknown"  # the schedule has not been established


# Live cadences describe a market that moves on its own; every other cadence is publication-based (a publisher releases
# discrete observations), so "the source's latest equals ours" means LATEST_PUBLISHED rather than FRESH.
LIVE_CADENCES = frozenset({Cadence.CONTINUOUS, Cadence.TRADING_SESSION})


class IdentityKind(StrEnum):
    INSTANT = "instant"  # an aware timestamp (a quote or trade time)
    DATE = "date"  # a calendar date
    MONTH = "month"
    QUARTER = "quarter"
    YEAR = "year"
    ORDINAL = "ordinal"  # a source-specific ordered identity (e.g. a tender number) within one namespace


PERIOD_KINDS = frozenset({IdentityKind.DATE, IdentityKind.MONTH, IdentityKind.QUARTER, IdentityKind.YEAR})


class Reason(StrEnum):
    NOT_IMPLEMENTED = "not_implemented"
    SOURCE_HAS_NEWER_OBSERVATION = "source_has_newer_observation"
    SOURCE_HAS_UNPERSISTED_OBSERVATION = "source_has_unpersisted_observation"
    SOURCE_CONFIRMS_LATEST = "source_confirms_latest"
    SOURCE_OLDER_THAN_PERSISTED = "source_older_than_persisted"
    SOURCE_NO_PUBLICATION = "source_no_publication"
    NO_OBSERVATION_SOURCE_ERROR = "no_observation_source_error"
    NO_OBSERVATION_NEVER_CHECKED = "no_observation_never_checked"
    NO_OBSERVATION_CHECK_EXPIRED = "no_observation_check_expired"
    WITHIN_AGE_WINDOW = "within_age_window"
    BEYOND_AGE_WINDOW = "beyond_age_window"
    WITHIN_PERIOD_LAG = "within_period_lag"
    BEYOND_PERIOD_LAG = "beyond_period_lag"
    MARKET_CLOSED_LATEST_SESSION_HELD = "market_closed_latest_session_held"
    MARKET_CLOSED_LATEST_SESSION_MISSING = "market_closed_latest_session_missing"
    NO_AGE_POLICY = "no_age_policy"


def _require_aware(value: datetime, name: str) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise FreshnessContractError(f"{name} must be a timezone-aware datetime")
    return value


@dataclass(frozen=True)
class ObservationId:
    """The identity of one observation: what it is OF (an instant or a period), not when it was published or retrieved.

    Ordered only against an identity of the same kind (and, for ORDINAL, the same namespace). Build with the classmethods."""

    kind: IdentityKind
    key: tuple
    namespace: str | None = None

    @classmethod
    def instant(cls, moment: datetime) -> ObservationId:
        _require_aware(moment, "instant identity")
        return cls(IdentityKind.INSTANT, (moment,))

    @classmethod
    def day(cls, value: date) -> ObservationId:
        if not isinstance(value, date) or isinstance(value, datetime):
            raise FreshnessContractError("date identity needs a date")
        return cls(IdentityKind.DATE, (value,))

    @classmethod
    def month(cls, year: int, month: int) -> ObservationId:
        if not 1 <= month <= 12:
            raise FreshnessContractError("month must be 1..12")
        return cls(IdentityKind.MONTH, (year, month))

    @classmethod
    def quarter(cls, year: int, quarter: int) -> ObservationId:
        if not 1 <= quarter <= 4:
            raise FreshnessContractError("quarter must be 1..4")
        return cls(IdentityKind.QUARTER, (year, quarter))

    @classmethod
    def year(cls, year: int) -> ObservationId:
        return cls(IdentityKind.YEAR, (year,))

    @classmethod
    def ordinal(cls, namespace: str, rank: int) -> ObservationId:
        if not namespace:
            raise FreshnessContractError("ordinal identity needs a namespace")
        return cls(IdentityKind.ORDINAL, (rank,), namespace)

    def _comparable(self, other: ObservationId) -> None:
        if not isinstance(other, ObservationId) or other.kind is not self.kind or other.namespace != self.namespace:
            raise FreshnessContractError(f"cannot order {self.kind}/{self.namespace} against "
                                         f"{getattr(other, 'kind', type(other).__name__)}/{getattr(other, 'namespace', None)}")

    def compare(self, other: ObservationId) -> int:
        """-1, 0 or 1. Raises FreshnessContractError for unlike kinds or namespaces (never ordered implicitly). Aware
        instants compare as absolute times, whatever their offsets."""
        self._comparable(other)
        a, b = self.key, other.key
        return (a > b) - (a < b)


@dataclass(frozen=True)
class Observation:
    """An observation's identity plus, where known, its publication time. The observation timestamp is the identity itself for
    INSTANT identities and does not exist for periods: a monthly figure is not an instantaneous market timestamp."""

    identity: ObservationId
    published_at: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.identity, ObservationId):
            raise FreshnessContractError("observation identity must be an ObservationId")
        if self.published_at is not None:
            _require_aware(self.published_at, "published_at")

    @property
    def observed_at(self) -> datetime | None:
        return self.identity.key[0] if self.identity.kind is IdentityKind.INSTANT else None


@dataclass(frozen=True)
class SourceCheck:
    """Result of the most recent check of the upstream source (performed elsewhere; nothing here contacts a source)."""

    state: SourceCheckState
    checked_at: datetime | None = None
    latest_observation: Observation | None = None

    def __post_init__(self) -> None:
        if self.state is SourceCheckState.NEVER_CHECKED:
            if self.checked_at is not None or self.latest_observation is not None:
                raise FreshnessContractError("a never-checked source has no check time and no observation")
            return
        _require_aware(self.checked_at, "checked_at")  # type: ignore[arg-type]
        if (self.state is SourceCheckState.SUCCESS) != (self.latest_observation is not None):
            raise FreshnessContractError("exactly a SUCCESS check carries the source's latest observation")


@dataclass(frozen=True)
class DatasetState:
    """What ZM Terminal holds. Ingestion times are carried for explanation only and never stand in for observation time."""

    coverage: Coverage
    latest_persisted: Observation | None = None
    last_ingestion_attempt_at: datetime | None = None
    last_ingestion_success_at: datetime | None = None

    def __post_init__(self) -> None:
        for name in ("last_ingestion_attempt_at", "last_ingestion_success_at"):
            if getattr(self, name) is not None:
                _require_aware(getattr(self, name), name)
        if self.coverage is Coverage.NOT_IMPLEMENTED and self.latest_persisted is not None:
            raise FreshnessContractError("a dataset that is not implemented cannot hold persisted observations")


@dataclass(frozen=True)
class MarketSession:
    """Explicit trading-calendar input for a TRADING_SESSION policy (no calendar is built here).

    `latest_completed_session` identifies the most recent completed session in the policy's identity kind (for example its
    closing instant, or its calendar date)."""

    is_open: bool
    latest_completed_session: ObservationId


@dataclass(frozen=True)
class FreshnessPolicy:
    """Explicit evaluation inputs for one dataset. None of these values is a provider SLA.

    - `source_check_valid_for`: how long a SUCCESS / NO_PUBLICATION check counts as current evidence.
    - `fresh_within`: age window for INSTANT identities (observation time vs `now`).
    - `max_period_lag`: allowed whole periods between the persisted period and the period containing `now` (period kinds).
    - `timezone`: calendar for period arithmetic (e.g. Africa/Lusaka, UTC+2); required with `max_period_lag`.
    """

    cadence: Cadence
    identity_kind: IdentityKind
    source_check_valid_for: timedelta
    fresh_within: timedelta | None = None
    max_period_lag: int | None = None
    timezone: tzinfo | None = None
    ordinal_namespace: str | None = None

    def __post_init__(self) -> None:
        if self.source_check_valid_for <= timedelta(0):
            raise FreshnessContractError("source_check_valid_for must be positive")
        if self.cadence in LIVE_CADENCES and self.identity_kind is not IdentityKind.INSTANT:
            raise FreshnessContractError("live cadences need INSTANT identities")
        if self.fresh_within is not None and (self.identity_kind is not IdentityKind.INSTANT or self.fresh_within < timedelta(0)):
            raise FreshnessContractError("fresh_within applies only to INSTANT identities and cannot be negative")
        if self.max_period_lag is not None:
            if self.identity_kind not in PERIOD_KINDS or self.max_period_lag < 0:
                raise FreshnessContractError("max_period_lag applies only to period identities and cannot be negative")
            if self.timezone is None:
                raise FreshnessContractError("max_period_lag needs an explicit timezone")
        if (self.identity_kind is IdentityKind.ORDINAL) != (self.ordinal_namespace is not None):
            raise FreshnessContractError("ordinal_namespace is required for, and only for, ORDINAL identities")

    @property
    def publication_based(self) -> bool:
        return self.cadence not in LIVE_CADENCES


@dataclass(frozen=True)
class FreshnessResult:
    """A structured, explainable decision. `freshness` is None when no freshness claim can be made (not implemented, or no
    persisted observation and no valid source evidence); `reason` always says why."""

    coverage: Coverage
    freshness: Freshness | None
    reason: Reason
    evaluated_at: datetime
    source_check_state: SourceCheckState
    source_checked_at: datetime | None
    source_check_current: bool
    latest_source_observation: Observation | None
    latest_persisted_observation: Observation | None
    last_ingestion_attempt_at: datetime | None
    last_ingestion_success_at: datetime | None
    observation_age: timedelta | None = None
    period_lag: int | None = None


def _period_index(identity: ObservationId) -> int:
    key = identity.key
    if identity.kind is IdentityKind.DATE:
        return key[0].toordinal()
    if identity.kind is IdentityKind.MONTH:
        return key[0] * 12 + key[1] - 1
    if identity.kind is IdentityKind.QUARTER:
        return key[0] * 4 + key[1] - 1
    return key[0]


def _current_period(kind: IdentityKind, local_day: date) -> ObservationId:
    if kind is IdentityKind.DATE:
        return ObservationId.day(local_day)
    if kind is IdentityKind.MONTH:
        return ObservationId.month(local_day.year, local_day.month)
    if kind is IdentityKind.QUARTER:
        return ObservationId.quarter(local_day.year, (local_day.month - 1) // 3 + 1)
    return ObservationId.year(local_day.year)


def _check_identity(policy: FreshnessPolicy, observation: Observation | None, name: str, now: datetime) -> None:
    if observation is None:
        return
    identity = observation.identity
    if identity.kind is not policy.identity_kind or identity.namespace != policy.ordinal_namespace:
        raise FreshnessContractError(f"{name} identity {identity.kind}/{identity.namespace} does not match the policy "
                                     f"({policy.identity_kind}/{policy.ordinal_namespace})")
    if observation.observed_at is not None and observation.observed_at > now:
        raise FreshnessContractError(f"{name} is in the future")


def evaluate_freshness(policy: FreshnessPolicy, dataset: DatasetState, source_check: SourceCheck, *, now: datetime,
                       session: MarketSession | None = None) -> FreshnessResult:
    """Deterministic freshness decision. Precedence (first match wins):

    1. coverage NOT_IMPLEMENTED -> no freshness (NOT_IMPLEMENTED), never UNAVAILABLE;
    2. nothing persisted -> UPDATE_MISSED if a SUCCESS check reported an observation; UNAVAILABLE if a current check reported
       NO_PUBLICATION; otherwise no freshness (the source state is unverified: error, never checked or expired);
    3. SUCCESS check with a newer source observation -> UPDATE_MISSED (whether or not the check is still current);
    4. SUCCESS check with an older source observation -> no freshness (SOURCE_OLDER_THAN_PERSISTED: inconsistent evidence);
    5. current SUCCESS check, equal observations, publication-based cadence -> LATEST_PUBLISHED;
    6. otherwise the persisted observation's own age under the policy: MARKET_CLOSED (TRADING_SESSION with a closed session
       whose latest completed session is held), FRESH or STALE; no age policy -> no freshness (NO_AGE_POLICY).
    """
    _require_aware(now, "now")
    if session is not None and policy.cadence is not Cadence.TRADING_SESSION:
        raise FreshnessContractError("a market session applies only to a TRADING_SESSION policy")
    if source_check.checked_at is not None and source_check.checked_at > now:
        raise FreshnessContractError("source check is in the future")
    for name in ("last_ingestion_attempt_at", "last_ingestion_success_at"):
        moment = getattr(dataset, name)
        if moment is not None and moment > now:
            raise FreshnessContractError(f"{name} is in the future")
    persisted = dataset.latest_persisted
    source = source_check.latest_observation
    _check_identity(policy, persisted, "persisted observation", now)
    _check_identity(policy, source, "source observation", now)
    current = (source_check.checked_at is not None
               and source_check.state in (SourceCheckState.SUCCESS, SourceCheckState.NO_PUBLICATION)
               and now - source_check.checked_at <= policy.source_check_valid_for)

    def result(freshness: Freshness | None, reason: Reason, *, age: timedelta | None = None,
               lag: int | None = None) -> FreshnessResult:
        return FreshnessResult(
            coverage=dataset.coverage, freshness=freshness, reason=reason, evaluated_at=now,
            source_check_state=source_check.state, source_checked_at=source_check.checked_at, source_check_current=current,
            latest_source_observation=source, latest_persisted_observation=persisted,
            last_ingestion_attempt_at=dataset.last_ingestion_attempt_at,
            last_ingestion_success_at=dataset.last_ingestion_success_at, observation_age=age, period_lag=lag)

    if dataset.coverage is Coverage.NOT_IMPLEMENTED:
        return result(None, Reason.NOT_IMPLEMENTED)

    if persisted is None:
        if source_check.state is SourceCheckState.SUCCESS:
            return result(Freshness.UPDATE_MISSED, Reason.SOURCE_HAS_UNPERSISTED_OBSERVATION)
        if source_check.state is SourceCheckState.NO_PUBLICATION:
            return result(Freshness.UNAVAILABLE, Reason.SOURCE_NO_PUBLICATION) if current \
                else result(None, Reason.NO_OBSERVATION_CHECK_EXPIRED)
        if source_check.state is SourceCheckState.ERROR:
            return result(None, Reason.NO_OBSERVATION_SOURCE_ERROR)
        return result(None, Reason.NO_OBSERVATION_NEVER_CHECKED)

    if source_check.state is SourceCheckState.SUCCESS:
        order = source.identity.compare(persisted.identity)  # type: ignore[union-attr]
        if order > 0:
            return result(Freshness.UPDATE_MISSED, Reason.SOURCE_HAS_NEWER_OBSERVATION)
        if order < 0:
            return result(None, Reason.SOURCE_OLDER_THAN_PERSISTED)
        if current and policy.publication_based:
            return result(Freshness.LATEST_PUBLISHED, Reason.SOURCE_CONFIRMS_LATEST)

    return _age_decision(policy, persisted, now, session, result)


def _age_decision(policy: FreshnessPolicy, persisted: Observation, now: datetime, session: MarketSession | None,
                  result) -> FreshnessResult:
    identity = persisted.identity
    if session is not None and not session.is_open:
        _check_identity(policy, Observation(session.latest_completed_session), "latest completed session", now)
        if identity.compare(session.latest_completed_session) >= 0:
            return result(Freshness.MARKET_CLOSED, Reason.MARKET_CLOSED_LATEST_SESSION_HELD)
        return result(Freshness.STALE, Reason.MARKET_CLOSED_LATEST_SESSION_MISSING)
    if identity.kind is IdentityKind.INSTANT and policy.fresh_within is not None:
        age = now - persisted.observed_at  # type: ignore[operator]
        if age <= policy.fresh_within:
            return result(Freshness.FRESH, Reason.WITHIN_AGE_WINDOW, age=age)
        return result(Freshness.STALE, Reason.BEYOND_AGE_WINDOW, age=age)
    if identity.kind in PERIOD_KINDS and policy.max_period_lag is not None:
        local_day = now.astimezone(policy.timezone).date()
        lag = _period_index(_current_period(identity.kind, local_day)) - _period_index(identity)
        if lag < 0:
            raise FreshnessContractError("persisted period is after the current period")
        if lag <= policy.max_period_lag:
            return result(Freshness.FRESH, Reason.WITHIN_PERIOD_LAG, lag=lag)
        return result(Freshness.STALE, Reason.BEYOND_PERIOD_LAG, lag=lag)
    return result(None, Reason.NO_AGE_POLICY)
