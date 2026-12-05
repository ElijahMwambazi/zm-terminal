"""Offline, synthetic tests for the shared freshness contract (no network, database, filesystem data or wall clock)."""

import ast
import inspect
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app.services import data_freshness as df
from app.services.data_freshness import (
    Cadence, Coverage, DatasetState, Freshness, FreshnessContractError, FreshnessPolicy, IdentityKind, MarketSession,
    Observation, ObservationId, Reason, SourceCheck, SourceCheckState, evaluate_freshness,
)

LUSAKA = timezone(timedelta(hours=2))  # the project's Africa/Lusaka convention (UTC+2, no DST)
UTC = timezone.utc
NOW = datetime(2026, 12, 5, 10, 0, tzinfo=LUSAKA)
DAY = timedelta(days=1)

NEVER = SourceCheck(SourceCheckState.NEVER_CHECKED)


def month(y, m, **kw):
    return Observation(ObservationId.month(y, m), **kw)


def instant(moment, **kw):
    return Observation(ObservationId.instant(moment), **kw)


def ok(observation, at=NOW - timedelta(hours=1)):
    return SourceCheck(SourceCheckState.SUCCESS, at, observation)


def error(at=NOW - timedelta(hours=1)):
    return SourceCheck(SourceCheckState.ERROR, at)


def no_pub(at=NOW - timedelta(hours=1)):
    return SourceCheck(SourceCheckState.NO_PUBLICATION, at)


def held(observation, **kw):
    return DatasetState(Coverage.IMPLEMENTED, observation, **kw)


MONTHLY = FreshnessPolicy(Cadence.MONTHLY, IdentityKind.MONTH, source_check_valid_for=7 * DAY, max_period_lag=2,
                          timezone=LUSAKA)
MONTHLY_NO_AGE = FreshnessPolicy(Cadence.MONTHLY, IdentityKind.MONTH, source_check_valid_for=7 * DAY, timezone=LUSAKA)
CONTINUOUS = FreshnessPolicy(Cadence.CONTINUOUS, IdentityKind.INSTANT, source_check_valid_for=timedelta(minutes=10),
                             fresh_within=timedelta(minutes=5))
SESSION = FreshnessPolicy(Cadence.TRADING_SESSION, IdentityKind.INSTANT, source_check_valid_for=timedelta(hours=1),
                          fresh_within=timedelta(minutes=30))


# --- UPDATE_MISSED needs positive proof -------------------------------------------------------------------------------

def test_successful_check_with_newer_source_observation_is_update_missed():
    r = evaluate_freshness(MONTHLY, held(month(2026, 10)), ok(month(2026, 11)), now=NOW)
    assert r.freshness is Freshness.UPDATE_MISSED and r.reason is Reason.SOURCE_HAS_NEWER_OBSERVATION
    assert r.latest_source_observation == month(2026, 11) and r.latest_persisted_observation == month(2026, 10)


def test_successful_check_with_nothing_persisted_is_update_missed():
    r = evaluate_freshness(MONTHLY, held(None), ok(month(2026, 11)), now=NOW)
    assert (r.freshness, r.reason) == (Freshness.UPDATE_MISSED, Reason.SOURCE_HAS_UNPERSISTED_OBSERVATION)


def test_newer_source_observation_from_an_expired_check_is_still_update_missed():
    # The source published November; ZM Terminal still holds October. That fact does not expire.
    r = evaluate_freshness(MONTHLY, held(month(2026, 10)), ok(month(2026, 11), at=NOW - 30 * DAY), now=NOW)
    assert r.freshness is Freshness.UPDATE_MISSED and r.source_check_current is False


@pytest.mark.parametrize("policy, observation", [
    (MONTHLY, month(2020, 1)),
    (MONTHLY_NO_AGE, month(2020, 1)),
    (CONTINUOUS, instant(NOW - 400 * DAY)),
    (SESSION, instant(NOW - 400 * DAY)),
])
@pytest.mark.parametrize("check", [NEVER, error(), error(NOW - 90 * DAY), no_pub()])
def test_old_observation_without_positive_proof_is_never_update_missed(policy, observation, check):
    r = evaluate_freshness(policy, held(observation), check, now=NOW)
    assert r.freshness is not Freshness.UPDATE_MISSED
    assert r.freshness in (Freshness.STALE, None)


def test_old_observation_and_no_check_is_stale_not_update_missed():
    r = evaluate_freshness(MONTHLY, held(month(2026, 1)), NEVER, now=NOW)
    assert (r.freshness, r.reason, r.period_lag) == (Freshness.STALE, Reason.BEYOND_PERIOD_LAG, 11)
    assert r.source_check_state is SourceCheckState.NEVER_CHECKED


def test_source_error_is_visible_and_not_proof_of_anything():
    r = evaluate_freshness(MONTHLY, held(month(2026, 1)), error(), now=NOW)
    assert r.freshness is Freshness.STALE and r.source_check_state is SourceCheckState.ERROR
    assert r.latest_source_observation is None and r.source_check_current is False


# --- LATEST_PUBLISHED ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("cadence, kind, persisted", [
    (Cadence.MONTHLY, IdentityKind.MONTH, ObservationId.month(2026, 9)),  # three calendar months behind December
    (Cadence.QUARTERLY, IdentityKind.QUARTER, ObservationId.quarter(2026, 2)),
    (Cadence.ANNUAL, IdentityKind.YEAR, ObservationId.year(2024)),  # an annual figure two years old
    (Cadence.IRREGULAR, IdentityKind.DATE, ObservationId.day(date(2026, 3, 1))),
    (Cadence.UNKNOWN, IdentityKind.MONTH, ObservationId.month(2025, 6)),
])
def test_confirmed_latest_publication_is_latest_published_even_for_an_earlier_period(cadence, kind, persisted):
    policy = FreshnessPolicy(cadence, kind, source_check_valid_for=7 * DAY, timezone=LUSAKA)
    r = evaluate_freshness(policy, held(Observation(persisted)), ok(Observation(persisted)), now=NOW)
    assert (r.freshness, r.reason) == (Freshness.LATEST_PUBLISHED, Reason.SOURCE_CONFIRMS_LATEST)


def test_no_expected_period_is_manufactured_from_the_calendar():
    # December 2026 with November the newest publication: the source confirms November, so nothing is missing.
    r = evaluate_freshness(MONTHLY, held(month(2026, 11)), ok(month(2026, 11)), now=NOW)
    assert r.freshness is Freshness.LATEST_PUBLISHED
    # Same data an age-only policy would flag (lag 10 > 2), but the confirmed check wins.
    r = evaluate_freshness(MONTHLY, held(month(2026, 2)), ok(month(2026, 2)), now=NOW)
    assert r.freshness is Freshness.LATEST_PUBLISHED


def test_expired_confirmation_falls_back_to_age_and_is_not_latest_published():
    r = evaluate_freshness(MONTHLY, held(month(2026, 2)), ok(month(2026, 2), at=NOW - 8 * DAY), now=NOW)
    assert (r.freshness, r.source_check_current) == (Freshness.STALE, False)


def test_live_cadence_never_reports_latest_published():
    obs = instant(NOW - timedelta(minutes=2))
    r = evaluate_freshness(CONTINUOUS, held(obs), ok(obs), now=NOW)
    assert r.freshness is Freshness.FRESH


def test_source_older_than_persisted_makes_no_claim():
    r = evaluate_freshness(MONTHLY, held(month(2026, 11)), ok(month(2026, 10)), now=NOW)
    assert (r.freshness, r.reason) == (None, Reason.SOURCE_OLDER_THAN_PERSISTED)


# --- continuous and session markets ----------------------------------------------------------------------------------

def test_current_continuous_observation_is_fresh_and_old_one_stale():
    r = evaluate_freshness(CONTINUOUS, held(instant(NOW - timedelta(minutes=5))), NEVER, now=NOW)
    assert (r.freshness, r.observation_age) == (Freshness.FRESH, timedelta(minutes=5))  # boundary is inclusive
    r = evaluate_freshness(CONTINUOUS, held(instant(NOW - timedelta(minutes=5, seconds=1))), NEVER, now=NOW)
    assert r.freshness is Freshness.STALE


def test_continuous_policy_never_becomes_market_closed():
    session = MarketSession(is_open=False, latest_completed_session=ObservationId.instant(NOW - DAY))
    with pytest.raises(FreshnessContractError):
        evaluate_freshness(CONTINUOUS, held(instant(NOW - DAY)), NEVER, now=NOW, session=session)
    # Without a session (the only legal input), a day-old BTC-like quote is simply stale.
    for check in (NEVER, error(), ok(instant(NOW - DAY))):
        r = evaluate_freshness(CONTINUOUS, held(instant(NOW - DAY)), check, now=NOW)
        assert r.freshness is Freshness.STALE


def test_closed_session_holding_latest_completed_session_is_market_closed():
    friday_close = datetime(2026, 12, 4, 16, 0, tzinfo=LUSAKA)
    saturday = datetime(2026, 12, 5, 11, 0, tzinfo=LUSAKA)
    session = MarketSession(is_open=False, latest_completed_session=ObservationId.instant(friday_close))
    r = evaluate_freshness(SESSION, held(instant(friday_close)), NEVER, now=saturday, session=session)
    assert (r.freshness, r.reason) == (Freshness.MARKET_CLOSED, Reason.MARKET_CLOSED_LATEST_SESSION_HELD)
    r = evaluate_freshness(SESSION, held(instant(friday_close - DAY)), NEVER, now=saturday, session=session)
    assert (r.freshness, r.reason) == (Freshness.STALE, Reason.MARKET_CLOSED_LATEST_SESSION_MISSING)


def test_open_session_uses_the_age_window():
    session = MarketSession(is_open=True, latest_completed_session=ObservationId.instant(NOW - DAY))
    r = evaluate_freshness(SESSION, held(instant(NOW - timedelta(minutes=10))), NEVER, now=NOW, session=session)
    assert r.freshness is Freshness.FRESH


@pytest.mark.parametrize("cadence", [Cadence.MONTHLY, Cadence.ANNUAL, Cadence.IRREGULAR, Cadence.DAILY])
def test_market_session_is_rejected_for_publication_cadences(cadence):
    kind = IdentityKind.YEAR if cadence is Cadence.ANNUAL else IdentityKind.MONTH
    policy = FreshnessPolicy(cadence, kind, source_check_valid_for=DAY, timezone=LUSAKA)
    session = MarketSession(is_open=False, latest_completed_session=ObservationId.year(2026))
    with pytest.raises(FreshnessContractError):
        evaluate_freshness(policy, held(None), NEVER, now=NOW, session=session)


# --- UNAVAILABLE, coverage and unverified states --------------------------------------------------------------------

def test_current_no_publication_with_nothing_held_is_unavailable():
    r = evaluate_freshness(MONTHLY, held(None), no_pub(), now=NOW)
    assert (r.freshness, r.reason) == (Freshness.UNAVAILABLE, Reason.SOURCE_NO_PUBLICATION)
    assert r.source_check_state is SourceCheckState.NO_PUBLICATION


@pytest.mark.parametrize("check, reason", [
    (error(), Reason.NO_OBSERVATION_SOURCE_ERROR),
    (NEVER, Reason.NO_OBSERVATION_NEVER_CHECKED),
    (no_pub(NOW - 8 * DAY), Reason.NO_OBSERVATION_CHECK_EXPIRED),
])
def test_nothing_held_without_valid_source_state_is_not_unavailable(check, reason):
    r = evaluate_freshness(MONTHLY, held(None), check, now=NOW)
    assert (r.freshness, r.reason) == (None, reason)


def test_source_error_and_no_publication_stay_distinguishable():
    a = evaluate_freshness(MONTHLY, held(None), error(), now=NOW)
    b = evaluate_freshness(MONTHLY, held(None), no_pub(), now=NOW)
    assert (a.source_check_state, a.freshness) == (SourceCheckState.ERROR, None)
    assert (b.source_check_state, b.freshness) == (SourceCheckState.NO_PUBLICATION, Freshness.UNAVAILABLE)


def test_not_implemented_coverage_is_not_freshness_unavailable():
    r = evaluate_freshness(MONTHLY, DatasetState(Coverage.NOT_IMPLEMENTED), no_pub(), now=NOW)
    assert (r.coverage, r.freshness, r.reason) == (Coverage.NOT_IMPLEMENTED, None, Reason.NOT_IMPLEMENTED)
    with pytest.raises(FreshnessContractError):
        DatasetState(Coverage.NOT_IMPLEMENTED, month(2026, 11))


def test_no_age_policy_makes_no_age_claim():
    r = evaluate_freshness(MONTHLY_NO_AGE, held(month(2020, 1)), NEVER, now=NOW)
    assert (r.freshness, r.reason) == (None, Reason.NO_AGE_POLICY)


# --- timestamps are never substituted for each other ------------------------------------------------------------------

def test_recent_ingestion_publication_and_check_do_not_make_an_old_observation_fresh():
    old = instant(NOW - timedelta(hours=3), published_at=NOW - timedelta(seconds=10))
    dataset = held(old, last_ingestion_attempt_at=NOW - timedelta(seconds=5), last_ingestion_success_at=NOW - timedelta(seconds=5))
    r = evaluate_freshness(CONTINUOUS, dataset, error(at=NOW - timedelta(seconds=1)), now=NOW)
    assert (r.freshness, r.observation_age) == (Freshness.STALE, timedelta(hours=3))
    assert r.last_ingestion_success_at == NOW - timedelta(seconds=5) and r.source_checked_at == NOW - timedelta(seconds=1)
    assert r.latest_persisted_observation.published_at == NOW - timedelta(seconds=10)


def test_period_observations_have_no_observation_timestamp():
    assert month(2026, 11, published_at=NOW).observed_at is None
    assert instant(NOW).observed_at == NOW


def test_old_ingestion_does_not_make_a_current_observation_stale():
    dataset = held(instant(NOW - timedelta(minutes=1)), last_ingestion_success_at=NOW - 30 * DAY)
    assert evaluate_freshness(CONTINUOUS, dataset, NEVER, now=NOW).freshness is Freshness.FRESH


# --- identity compatibility ------------------------------------------------------------------------------------------

def test_unlike_identity_kinds_are_never_ordered():
    with pytest.raises(FreshnessContractError):
        ObservationId.month(2026, 11).compare(ObservationId.quarter(2026, 4))
    with pytest.raises(FreshnessContractError):
        ObservationId.ordinal("boz-tbill", 5).compare(ObservationId.ordinal("boz-bond", 4))
    with pytest.raises(FreshnessContractError):
        evaluate_freshness(MONTHLY, held(month(2026, 10)), ok(Observation(ObservationId.quarter(2026, 4))), now=NOW)
    with pytest.raises(FreshnessContractError):
        evaluate_freshness(MONTHLY, held(Observation(ObservationId.day(date(2026, 11, 1)))), NEVER, now=NOW)


def test_ordinal_identities_compare_within_one_namespace():
    policy = FreshnessPolicy(Cadence.IRREGULAR, IdentityKind.ORDINAL, source_check_valid_for=DAY, ordinal_namespace="tender")
    r = evaluate_freshness(policy, held(Observation(ObservationId.ordinal("tender", 41))),
                           ok(Observation(ObservationId.ordinal("tender", 42))), now=NOW)
    assert r.freshness is Freshness.UPDATE_MISSED
    r = evaluate_freshness(policy, held(Observation(ObservationId.ordinal("tender", 42))), NEVER, now=NOW)
    assert r.reason is Reason.NO_AGE_POLICY


def test_instants_with_different_offsets_compare_as_absolute_times():
    a = ObservationId.instant(datetime(2026, 12, 5, 8, 0, tzinfo=UTC))
    b = ObservationId.instant(datetime(2026, 12, 5, 10, 0, tzinfo=LUSAKA))
    assert a.compare(b) == 0
    obs_utc, obs_lusaka = Observation(a), Observation(b)
    policy = FreshnessPolicy(Cadence.DAILY, IdentityKind.INSTANT, source_check_valid_for=DAY)
    r = evaluate_freshness(policy, held(obs_lusaka), ok(obs_utc), now=NOW)
    assert r.freshness is Freshness.LATEST_PUBLISHED


# --- timezone / calendar boundaries ----------------------------------------------------------------------------------

def test_month_boundary_uses_the_policy_timezone_not_utc():
    # 2026-11-30 23:30 UTC is already 2026-12-01 01:30 in Lusaka.
    late_utc = datetime(2026, 11, 30, 23, 30, tzinfo=UTC)
    policy = replace(MONTHLY, max_period_lag=0)
    assert evaluate_freshness(policy, held(month(2026, 11)), NEVER, now=late_utc).freshness is Freshness.STALE
    utc_policy = replace(policy, timezone=UTC)
    assert evaluate_freshness(utc_policy, held(month(2026, 11)), NEVER, now=late_utc).freshness is Freshness.FRESH


def test_year_and_quarter_lag_across_year_end():
    jan = datetime(2027, 1, 1, 0, 30, tzinfo=LUSAKA)
    q = FreshnessPolicy(Cadence.QUARTERLY, IdentityKind.QUARTER, source_check_valid_for=DAY, max_period_lag=1, timezone=LUSAKA)
    r = evaluate_freshness(q, held(Observation(ObservationId.quarter(2026, 4))), NEVER, now=jan)
    assert (r.freshness, r.period_lag) == (Freshness.FRESH, 1)
    y = FreshnessPolicy(Cadence.ANNUAL, IdentityKind.YEAR, source_check_valid_for=DAY, max_period_lag=1, timezone=LUSAKA)
    r = evaluate_freshness(y, held(Observation(ObservationId.year(2025))), NEVER, now=jan)
    assert (r.freshness, r.period_lag) == (Freshness.STALE, 2)


def test_check_validity_boundary_is_inclusive():
    r = evaluate_freshness(MONTHLY, held(month(2026, 2)), ok(month(2026, 2), at=NOW - 7 * DAY), now=NOW)
    assert r.freshness is Freshness.LATEST_PUBLISHED


# --- contract validation ---------------------------------------------------------------------------------------------

def test_naive_and_future_inputs_fail_closed():
    naive = datetime(2026, 12, 5, 10, 0)
    with pytest.raises(FreshnessContractError):
        evaluate_freshness(MONTHLY, held(None), NEVER, now=naive)
    with pytest.raises(FreshnessContractError):
        ObservationId.instant(naive)
    with pytest.raises(FreshnessContractError):
        SourceCheck(SourceCheckState.ERROR, naive)
    with pytest.raises(FreshnessContractError):
        evaluate_freshness(MONTHLY, held(None), error(at=NOW + DAY), now=NOW)
    with pytest.raises(FreshnessContractError):
        evaluate_freshness(CONTINUOUS, held(instant(NOW + timedelta(minutes=1))), NEVER, now=NOW)
    with pytest.raises(FreshnessContractError):
        evaluate_freshness(MONTHLY, held(month(2027, 1)), NEVER, now=NOW)
    with pytest.raises(FreshnessContractError):
        evaluate_freshness(MONTHLY, held(None, last_ingestion_attempt_at=NOW + DAY), NEVER, now=NOW)


@pytest.mark.parametrize("kwargs", [
    dict(state=SourceCheckState.SUCCESS, checked_at=NOW),  # success without an observation
    dict(state=SourceCheckState.ERROR, checked_at=NOW, latest_observation=month(2026, 1)),
    dict(state=SourceCheckState.NO_PUBLICATION, checked_at=NOW, latest_observation=month(2026, 1)),
    dict(state=SourceCheckState.NEVER_CHECKED, checked_at=NOW),
    dict(state=SourceCheckState.ERROR),  # a performed check needs its time
])
def test_inconsistent_source_checks_are_rejected(kwargs):
    with pytest.raises(FreshnessContractError):
        SourceCheck(**kwargs)


@pytest.mark.parametrize("kwargs", [
    dict(cadence=Cadence.CONTINUOUS, identity_kind=IdentityKind.MONTH, source_check_valid_for=DAY),
    dict(cadence=Cadence.MONTHLY, identity_kind=IdentityKind.MONTH, source_check_valid_for=DAY, max_period_lag=1),  # no tz
    dict(cadence=Cadence.MONTHLY, identity_kind=IdentityKind.MONTH, source_check_valid_for=DAY, fresh_within=DAY),
    dict(cadence=Cadence.CONTINUOUS, identity_kind=IdentityKind.INSTANT, source_check_valid_for=DAY, max_period_lag=1,
         timezone=LUSAKA),
    dict(cadence=Cadence.MONTHLY, identity_kind=IdentityKind.MONTH, source_check_valid_for=timedelta(0)),
    dict(cadence=Cadence.IRREGULAR, identity_kind=IdentityKind.ORDINAL, source_check_valid_for=DAY),  # no namespace
    dict(cadence=Cadence.MONTHLY, identity_kind=IdentityKind.MONTH, source_check_valid_for=DAY, max_period_lag=-1,
         timezone=LUSAKA),
])
def test_inconsistent_policies_are_rejected(kwargs):
    with pytest.raises(FreshnessContractError):
        FreshnessPolicy(**kwargs)


def test_result_is_deterministic_and_structured():
    args = (MONTHLY, held(month(2026, 10)), ok(month(2026, 11)))
    first, second = evaluate_freshness(*args, now=NOW), evaluate_freshness(*args, now=NOW)
    assert first == second and first.evaluated_at == NOW
    assert first.freshness.value == "update_missed" and first.reason.value == "source_has_newer_observation"


def test_evaluator_module_is_pure():
    tree = ast.parse(inspect.getsource(df))
    imported = {n.module.split(".")[0] if isinstance(n, ast.ImportFrom) else a.name.split(".")[0]
                for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
                for a in (n.names if isinstance(n, ast.Import) else [n])}
    assert imported <= {"__future__", "dataclasses", "datetime", "enum"}
    calls = {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    assert not calls & {"now", "utcnow", "today", "time", "open", "getenv"}
    names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert "environ" not in names


# --- P2-1: absolute UTC time (DST folds) ----------------------------------------------------------------------------

NY = ZoneInfo("America/New_York")
FOLD0 = datetime(2026, 11, 1, 1, 30, tzinfo=NY)  # 05:30 UTC (EDT)
FOLD1 = datetime(2026, 11, 1, 1, 30, fold=1, tzinfo=NY)  # 06:30 UTC (EST), one hour later
INSTANT_DAILY = FreshnessPolicy(Cadence.DAILY, IdentityKind.INSTANT, source_check_valid_for=timedelta(minutes=30),
                                fresh_within=timedelta(minutes=30))


def test_fold_instants_are_ordered_by_absolute_time():
    assert FOLD0 == FOLD1  # the stdlib compares same-tzinfo datetimes by wall clock: the hazard being guarded
    a, b = ObservationId.instant(FOLD0), ObservationId.instant(FOLD1)
    assert a.compare(b) == -1 and b.compare(a) == 1 and a != b


def test_fold0_persisted_fold1_source_is_update_missed():
    r = evaluate_freshness(CONTINUOUS, held(instant(FOLD0)), ok(instant(FOLD1), at=FOLD1), now=FOLD1)
    assert (r.freshness, r.reason) == (Freshness.UPDATE_MISSED, Reason.SOURCE_HAS_NEWER_OBSERVATION)


def test_fold_age_is_the_real_elapsed_hour():
    r = evaluate_freshness(CONTINUOUS, held(instant(FOLD0)), NEVER, now=FOLD1)
    assert (r.freshness, r.observation_age) == (Freshness.STALE, timedelta(hours=1))


def test_source_check_currentness_across_the_fold():
    obs = instant(FOLD0 - timedelta(minutes=10))
    r = evaluate_freshness(INSTANT_DAILY, held(obs), ok(obs, at=FOLD0), now=FOLD1)  # wall clock equal, an hour elapsed
    assert r.source_check_current is False and r.freshness is Freshness.STALE
    r = evaluate_freshness(INSTANT_DAILY, held(obs), ok(obs, at=FOLD0), now=FOLD0)
    assert r.source_check_current is True and r.freshness is Freshness.LATEST_PUBLISHED


def test_future_checks_use_absolute_time_across_the_fold():
    with pytest.raises(FreshnessContractError):  # observation at 06:30 UTC evaluated at 05:30 UTC
        evaluate_freshness(CONTINUOUS, held(instant(FOLD1)), NEVER, now=FOLD0)
    with pytest.raises(FreshnessContractError):
        evaluate_freshness(CONTINUOUS, held(instant(FOLD0)), error(at=FOLD1), now=FOLD0)


def test_same_instant_in_different_representations_is_equal():
    utc = datetime(2026, 11, 1, 6, 30, tzinfo=UTC)
    reps = (FOLD1, utc, utc.astimezone(LUSAKA), utc.astimezone(ZoneInfo("Africa/Lusaka")))
    ids = [ObservationId.instant(r) for r in reps]
    assert all(i == ids[0] and i.compare(ids[0]) == 0 for i in ids)
    assert ids[0].key[0].tzinfo is timezone.utc


# --- P2-2: expired older-source checks do not suppress evaluation -----------------------------------------------------

def test_expired_older_source_check_falls_through_to_period_lag():
    r = evaluate_freshness(MONTHLY, held(month(2026, 11)), ok(month(2026, 10), at=NOW - 30 * DAY), now=NOW)
    assert (r.freshness, r.reason, r.period_lag) == (Freshness.FRESH, Reason.WITHIN_PERIOD_LAG, 1)
    assert r.source_check_current is False and r.latest_source_observation == month(2026, 10)  # history kept
    assert r.source_check_state is SourceCheckState.SUCCESS


def test_expired_older_source_check_with_stale_store_is_stale():
    r = evaluate_freshness(MONTHLY, held(month(2026, 6)), ok(month(2026, 5), at=NOW - 30 * DAY), now=NOW)
    assert (r.freshness, r.reason) == (Freshness.STALE, Reason.BEYOND_PERIOD_LAG)


def test_expired_older_source_check_falls_through_to_instant_age():
    obs = instant(NOW - timedelta(minutes=1))
    r = evaluate_freshness(CONTINUOUS, held(obs), ok(instant(NOW - timedelta(hours=2)), at=NOW - timedelta(hours=1)), now=NOW)
    assert (r.freshness, r.source_check_current) == (Freshness.FRESH, False)


def test_current_older_source_check_is_still_a_contradiction():
    r = evaluate_freshness(MONTHLY, held(month(2026, 11)), ok(month(2026, 10), at=NOW - DAY), now=NOW)
    assert (r.freshness, r.reason, r.source_check_current) == (None, Reason.SOURCE_OLDER_THAN_PERSISTED, True)


def test_expired_newer_source_check_still_proves_update_missed():
    r = evaluate_freshness(MONTHLY, held(month(2026, 9)), ok(month(2026, 10), at=NOW - 60 * DAY), now=NOW)
    assert (r.freshness, r.reason, r.source_check_current) == (Freshness.UPDATE_MISSED, Reason.SOURCE_HAS_NEWER_OBSERVATION,
                                                               False)


# --- P2-3: every input is validated before any decision ---------------------------------------------------------------

def test_future_publication_time_is_rejected_even_when_data_would_be_fresh():
    obs = instant(NOW - timedelta(seconds=10), published_at=NOW + DAY)
    with pytest.raises(FreshnessContractError):
        evaluate_freshness(CONTINUOUS, held(obs), NEVER, now=NOW)
    with pytest.raises(FreshnessContractError):  # also on the source side, before UPDATE_MISSED
        evaluate_freshness(CONTINUOUS, held(None), ok(obs), now=NOW)


def test_publication_after_the_period_but_before_now_is_valid():
    r = evaluate_freshness(MONTHLY, held(month(2026, 10, published_at=NOW - DAY)), ok(month(2026, 10)), now=NOW)
    assert r.freshness is Freshness.LATEST_PUBLISHED


def test_future_month_is_rejected_before_latest_published():
    with pytest.raises(FreshnessContractError):
        evaluate_freshness(MONTHLY, held(month(2027, 1)), ok(month(2027, 1)), now=NOW)


def test_future_source_month_is_rejected_before_update_missed():
    with pytest.raises(FreshnessContractError):
        evaluate_freshness(MONTHLY, held(month(2026, 11)), ok(month(2027, 1)), now=NOW)
    with pytest.raises(FreshnessContractError):
        evaluate_freshness(MONTHLY, held(None), ok(month(2027, 1)), now=NOW)


@pytest.mark.parametrize("kind, cadence, future, current", [
    (IdentityKind.QUARTER, Cadence.QUARTERLY, ObservationId.quarter(2027, 1), ObservationId.quarter(2026, 4)),
    (IdentityKind.YEAR, Cadence.ANNUAL, ObservationId.year(2027), ObservationId.year(2026)),
    (IdentityKind.DATE, Cadence.DAILY, ObservationId.day(date(2026, 12, 6)), ObservationId.day(date(2026, 12, 5))),
    (IdentityKind.MONTH, Cadence.MONTHLY, ObservationId.month(2027, 1), ObservationId.month(2026, 12)),
])
def test_future_periods_rejected_and_current_period_accepted(kind, cadence, future, current):
    policy = FreshnessPolicy(cadence, kind, source_check_valid_for=DAY, timezone=LUSAKA)
    with pytest.raises(FreshnessContractError):
        evaluate_freshness(policy, held(Observation(future)), ok(Observation(future)), now=NOW)
    r = evaluate_freshness(policy, held(Observation(current)), ok(Observation(current)), now=NOW)
    assert r.freshness is Freshness.LATEST_PUBLISHED


def test_future_period_uses_the_policy_calendar_not_utc():
    late_utc = datetime(2026, 11, 30, 23, 30, tzinfo=UTC)  # 2026-12-01 01:30 in Lusaka
    december = month(2026, 12)
    check = ok(december, at=late_utc - timedelta(minutes=5))
    r = evaluate_freshness(MONTHLY, held(december), check, now=late_utc)  # current in Lusaka: accepted
    assert r.freshness is Freshness.LATEST_PUBLISHED
    with pytest.raises(FreshnessContractError):  # still November in UTC: December is a future period there
        evaluate_freshness(replace(MONTHLY, timezone=UTC), held(december), check, now=late_utc)


def test_ordinal_identity_is_not_treated_as_a_calendar_period():
    policy = FreshnessPolicy(Cadence.IRREGULAR, IdentityKind.ORDINAL, source_check_valid_for=DAY, ordinal_namespace="tender")
    big = Observation(ObservationId.ordinal("tender", 999_999))  # would be "year 999999" if read as a period
    r = evaluate_freshness(policy, held(big), ok(big), now=NOW)
    assert r.freshness is Freshness.LATEST_PUBLISHED


def test_validation_precedes_the_coverage_gate():
    with pytest.raises(FreshnessContractError):
        evaluate_freshness(MONTHLY, DatasetState(Coverage.NOT_IMPLEMENTED), error(at=NOW + DAY), now=NOW)


def test_future_session_identity_is_rejected():
    session = MarketSession(is_open=False, latest_completed_session=ObservationId.instant(NOW + DAY))
    with pytest.raises(FreshnessContractError):
        evaluate_freshness(SESSION, held(instant(NOW - DAY)), NEVER, now=NOW, session=session)


def test_period_policies_need_an_explicit_calendar_timezone():
    for kind in (IdentityKind.DATE, IdentityKind.MONTH, IdentityKind.QUARTER, IdentityKind.YEAR):
        with pytest.raises(FreshnessContractError):
            FreshnessPolicy(Cadence.UNKNOWN, kind, source_check_valid_for=DAY)
    with pytest.raises(FreshnessContractError):
        FreshnessPolicy(Cadence.CONTINUOUS, IdentityKind.INSTANT, source_check_valid_for=DAY, timezone=LUSAKA)


# --- P2-4: ObservationId invariants at construction --------------------------------------------------------------------

@pytest.mark.parametrize("build", [
    lambda: ObservationId.month(2026, 0),
    lambda: ObservationId.month(2026, 13),
    lambda: ObservationId.month(2026, 11.5),
    lambda: ObservationId.month(2026.0, 11),
    lambda: ObservationId.month(2026, True),
    lambda: ObservationId.month("2026", 11),
    lambda: ObservationId.quarter(2026, 0),
    lambda: ObservationId.quarter(2026, 5),
    lambda: ObservationId.year(2026.0),
    lambda: ObservationId.year(True),
    lambda: ObservationId.year("2026"),
    lambda: ObservationId.year(0),
    lambda: ObservationId.year(10_000),
    lambda: ObservationId.day(datetime(2026, 12, 5, tzinfo=LUSAKA)),
    lambda: ObservationId.day("2026-12-05"),
    lambda: ObservationId.instant(datetime(2026, 12, 5)),
    lambda: ObservationId.instant(date(2026, 12, 5)),
    lambda: ObservationId.ordinal("", 1),
    lambda: ObservationId.ordinal("   ", 1),
    lambda: ObservationId.ordinal(None, 1),
    lambda: ObservationId.ordinal("tender", 1.0),
    lambda: ObservationId.ordinal("tender", True),
], ids=lambda f: "")
def test_malformed_identities_are_rejected_by_factories(build):
    with pytest.raises(FreshnessContractError):
        build()


@pytest.mark.parametrize("kind, key, namespace", [
    (IdentityKind.MONTH, (2026, 13), None),
    (IdentityKind.MONTH, (2026, 11.5), None),
    (IdentityKind.MONTH, (2026,), None),  # wrong shape
    (IdentityKind.MONTH, (2026, 11, 1), None),  # extra member
    (IdentityKind.MONTH, [2026, 11], None),  # not a tuple
    (IdentityKind.MONTH, (2026, 11), "calendar"),  # namespace on a calendar identity
    (IdentityKind.QUARTER, (2026, 5), None),
    (IdentityKind.YEAR, (2026.0,), None),
    (IdentityKind.YEAR, (False,), None),
    (IdentityKind.YEAR, 2026, None),
    (IdentityKind.DATE, (date(2026, 12, 5), date(2026, 12, 6)), None),
    (IdentityKind.INSTANT, (datetime(2026, 12, 5),), None),  # naive
    (IdentityKind.INSTANT, datetime(2026, 12, 5, tzinfo=UTC), None),  # missing tuple wrapper
    (IdentityKind.INSTANT, ((datetime(2026, 12, 5, tzinfo=UTC),),), None),  # extra wrapper
    (IdentityKind.INSTANT, (datetime(2026, 12, 5, tzinfo=UTC),), "x"),
    (IdentityKind.ORDINAL, (5,), None),  # missing namespace
    (IdentityKind.ORDINAL, (5,), " "),
    (IdentityKind.ORDINAL, ("5",), "tender"),
    (IdentityKind.ORDINAL, (5, 6), "tender"),
    ("month", (2026, 11), None),  # kind must be the enum
])
def test_malformed_identities_are_rejected_by_direct_construction(kind, key, namespace):
    with pytest.raises(FreshnessContractError):
        ObservationId(kind, key, namespace)


def test_valid_identity_boundaries_are_accepted():
    for identity in (ObservationId.month(2026, 1), ObservationId.month(2026, 12), ObservationId.quarter(2026, 1),
                     ObservationId.quarter(2026, 4), ObservationId.year(1), ObservationId.year(9999),
                     ObservationId(IdentityKind.MONTH, (2026, 11)), ObservationId.day(date(2024, 2, 29)),
                     ObservationId.ordinal("tender", 0), ObservationId.ordinal("tender", -3)):
        assert identity.compare(identity) == 0


def test_malformed_identity_can_no_longer_reach_latest_published():
    with pytest.raises(FreshnessContractError):
        bad = Observation(ObservationId(IdentityKind.MONTH, (2026, 13)))
        evaluate_freshness(MONTHLY, held(bad), ok(bad), now=NOW)


def test_wrong_namespace_does_not_match_the_policy():
    policy = FreshnessPolicy(Cadence.IRREGULAR, IdentityKind.ORDINAL, source_check_valid_for=DAY, ordinal_namespace="tender")
    with pytest.raises(FreshnessContractError):
        evaluate_freshness(policy, held(Observation(ObservationId.ordinal("bond", 1))), NEVER, now=NOW)
    for namespace in (None, "", "  "):
        with pytest.raises(FreshnessContractError):
            FreshnessPolicy(Cadence.IRREGULAR, IdentityKind.ORDINAL, source_check_valid_for=DAY, ordinal_namespace=namespace)
