"""The IMF Copper importer as a real observability producer: guarded disposable PostgreSQL, SYNTHETIC IMF responses, no network.

Every migration (001-018) is installed in a reset `public` schema with a throwaway application role (make_env), and the importer runs
over a real login as that role, so the production privileges (Copper: SELECT/INSERT/UPDATE; ledger: SELECT/INSERT only) are exercised."""

import asyncio
from datetime import date, datetime, timezone
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import text

from app.jobs import backfill_copper as job
from app.services.copper_store import CopperConflictError
from app.services.data_freshness import Observation, ObservationId, SourceCheck, SourceCheckState
from app.services.data_observability import IngestionTimestamps, fetch_ingestion_timestamps, fetch_latest_source_check
from test_application_role_privileges import make_env, one
from test_copper import NOW, SERIES, client_for, make_payload, serve

UTC = timezone.utc
PAIR = ("copper.monthly", "imf.pcps")
MAY = Observation(ObservationId.month(2026, 5))


def at(minute, second=0):
    return datetime(2026, 11, 14, 12, minute, second, tzinfo=UTC)


def clock(*instants):
    queue = list(instants)
    return lambda: queue.pop(0)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def env(disposable_database):
    with make_env(disposable_database) as e:
        yield e


def ledger(env):
    with env.admin.connect() as c:
        checks = c.execute(text("SELECT id, dataset_key, source_key, checked_at, state, observation_kind, observation_year, "
                                "observation_subperiod, observation_published_at, error_code FROM market_data_observability_source_checks "
                                "ORDER BY id")).all()
        attempts = c.execute(text("SELECT id, dataset_key, source_key, started_at, source_check_id "
                                  "FROM market_data_observability_ingestion_attempts ORDER BY id")).all()
        results = c.execute(text("SELECT attempt_id, finished_at, outcome, error_code FROM market_data_observability_ingestion_results "
                                 "ORDER BY attempt_id")).all()
    return checks, attempts, results


def test_import_then_no_op_rerun_are_both_observable_end_to_end(env):
    result = run(job.run_import(date(2026, 1, 1), None, client=client_for(serve(SERIES)[0]), engine=env.app, now=NOW,
                                clock=clock(at(0, 1), at(0, 2), at(0, 3))))
    assert result == {"months_requested": 5, "selected": 4, "not_published": 1, "inserted": 4, "already_present": 0}
    with env.admin.connect() as c:
        assert one(c, "SELECT COUNT(*) FROM global_copper_prices") == 4
    assert fetch_latest_source_check(*PAIR, engine=env.app) == SourceCheck(SourceCheckState.SUCCESS, at(0, 1), MAY)
    assert fetch_ingestion_timestamps(*PAIR, engine=env.app) == IngestionTimestamps(at(0, 2), at(0, 3))

    again = run(job.run_import(date(2026, 1, 1), None, client=client_for(serve(SERIES)[0]), engine=env.app, now=NOW,
                               clock=clock(at(5, 1), at(5, 2), at(5, 3))))
    assert (again["inserted"], again["already_present"]) == (0, 4)
    checks, attempts, results = ledger(env)
    assert [(c.checked_at, c.state, c.observation_kind, c.observation_year, c.observation_subperiod, c.observation_published_at,
             c.error_code) for c in checks] == [(at(0, 1), "success", "month", 2026, 5, None, None),
                                                (at(5, 1), "success", "month", 2026, 5, None, None)]
    assert [(a.dataset_key, a.source_key, a.started_at, a.source_check_id) for a in attempts] == [
        (*PAIR, at(0, 2), checks[0].id), (*PAIR, at(5, 2), checks[1].id)]  # each attempt is linked to its own run's check
    assert [(r.attempt_id, r.finished_at, r.outcome, r.error_code) for r in results] == [
        (attempts[0].id, at(0, 3), "success", None), (attempts[1].id, at(5, 3), "success", None)]  # the no-op is a success
    assert fetch_latest_source_check(*PAIR, engine=env.app) == SourceCheck(SourceCheckState.SUCCESS, at(5, 1), MAY)
    assert fetch_ingestion_timestamps(*PAIR, engine=env.app) == IngestionTimestamps(at(5, 2), at(5, 3))


def test_the_recorded_latest_is_the_source_month_even_for_a_narrow_requested_range(env):
    result = run(job.run_import(date(2026, 1, 1), date(2026, 2, 1), client=client_for(serve(SERIES)[0]), engine=env.app, now=NOW,
                                clock=clock(at(0, 1), at(0, 2), at(0, 3))))
    assert (result["selected"], result["inserted"]) == (2, 2)
    assert fetch_latest_source_check(*PAIR, engine=env.app).latest_observation == MAY


def test_a_copper_conflict_rolls_back_copper_but_keeps_the_check_attempt_and_error_result(env):
    run(job.run_import(date(2026, 1, 1), None, client=client_for(serve(SERIES)[0]), engine=env.app, now=NOW,
                       clock=clock(at(0, 1), at(0, 2), at(0, 3))))
    revised = dict(SERIES, **{"2026-M02": "12100.30", "2026-M06": "14000.5"})  # a revision AND a new month: nothing may be written
    with pytest.raises(CopperConflictError) as raised:
        run(job.run_import(date(2026, 1, 1), None, client=client_for(serve(revised)[0]), engine=env.app, now=NOW,
                           clock=clock(at(5, 1), at(5, 2), at(5, 3))))
    assert "COPPER 2026-02" in str(raised.value) and "12100" not in str(raised.value)
    with env.admin.connect() as c:
        assert one(c, "SELECT COUNT(*) FROM global_copper_prices") == 4  # the June month was rolled back with the conflict
        assert one(c, "SELECT value FROM global_copper_prices WHERE period_start = '2026-02-01'") == Decimal("12100.25")
    checks, attempts, results = ledger(env)
    assert (checks[-1].state, checks[-1].observation_year, checks[-1].observation_subperiod) == ("success", 2026, 6)
    assert attempts[-1].source_check_id == checks[-1].id
    assert (results[-1].attempt_id, results[-1].finished_at, results[-1].outcome, results[-1].error_code) == (
        attempts[-1].id, at(5, 3), "error", "store.conflict")
    assert fetch_ingestion_timestamps(*PAIR, engine=env.app) == IngestionTimestamps(at(5, 2), at(0, 3))  # failure keeps the success
    with env.admin.connect() as c:  # nothing from the source or the exception is stored anywhere in the ledger
        dump = str(c.execute(text("SELECT * FROM market_data_observability_source_checks")).all()) + \
            str(c.execute(text("SELECT * FROM market_data_observability_ingestion_results")).all())
    assert "12100" not in dump and "COPPER" not in dump and "imf.org" not in dump


def test_source_errors_are_recorded_without_attempts_or_copper_rows(env):
    with pytest.raises(httpx.HTTPStatusError):
        run(job.run_import(date(2026, 1, 1), None, client=client_for(lambda r: httpx.Response(503, text="upstream body")),
                           engine=env.app, now=NOW, clock=clock(at(0, 1))))
    bad = client_for(lambda r: httpx.Response(200, json={"data": {}}, headers={"content-type": "application/json"}))
    with pytest.raises(job.ImfCopperError):
        run(job.run_import(date(2026, 1, 1), None, client=bad, engine=env.app, now=NOW, clock=clock(at(1, 1))))
    checks, attempts, results = ledger(env)
    assert [(c.checked_at, c.state, c.observation_kind, c.error_code) for c in checks] == [
        (at(0, 1), "error", None, "source.http_error"), (at(1, 1), "error", None, "source.invalid_response")]
    assert attempts == [] and results == []
    assert fetch_latest_source_check(*PAIR, engine=env.app) == SourceCheck(SourceCheckState.ERROR, at(1, 1))
    assert fetch_ingestion_timestamps(*PAIR, engine=env.app) == IngestionTimestamps(None, None)
    with env.admin.connect() as c:
        assert one(c, "SELECT COUNT(*) FROM global_copper_prices") == 0


def test_post_source_range_error_and_empty_selection_record_only_the_check(env):
    with pytest.raises(job.BackfillError):
        run(job.run_import(date(2026, 6, 1), None, client=client_for(serve(SERIES)[0]), engine=env.app, now=NOW, clock=clock(at(0, 1))))
    result = run(job.run_import(date(2026, 3, 1), date(2026, 3, 1), client=client_for(serve(SERIES)[0]), engine=env.app, now=NOW,
                                clock=clock(at(1, 1))))
    assert result["selected"] == 0
    checks, attempts, results = ledger(env)
    assert [(c.state, c.observation_subperiod) for c in checks] == [("success", 5), ("success", 5)]
    assert attempts == [] and results == []


def test_dry_run_leaves_the_ledger_and_copper_untouched(env):
    result = run(job.run_import(date(2026, 1, 1), None, dry_run=True, client=client_for(serve(SERIES)[0]), engine=env.app, now=NOW))
    assert result["selected"] == 4
    assert ledger(env) == ([], [], [])
    assert fetch_latest_source_check(*PAIR, engine=env.app) == SourceCheck(SourceCheckState.NEVER_CHECKED)


# ---------------------------------------------------------------------------- malformed calendar content (year 0000) is a source error
YEAR_ZERO = make_payload({"0000-M01": "98765.4321", "2026-M01": "12000.5"})


def year_zero_client():
    return client_for(lambda r: httpx.Response(200, json=YEAR_ZERO, headers={"content-type": "application/json"}))


def copper_rows(env):
    with env.admin.connect() as c:
        return one(c, "SELECT COUNT(*) FROM global_copper_prices")


def test_year_zero_source_writes_one_invalid_response_check_and_nothing_else(env):
    with pytest.raises(job.ImfCopperError):
        run(job.run_import(date(2026, 1, 1), None, client=year_zero_client(), engine=env.app, now=NOW, clock=clock(at(0, 1))))
    checks, attempts, results = ledger(env)
    assert [(c.dataset_key, c.source_key, c.checked_at, c.state, c.observation_kind, c.observation_year, c.observation_subperiod,
             c.observation_published_at, c.error_code) for c in checks] == [
        (*PAIR, at(0, 1), "error", None, None, None, None, "source.invalid_response")]
    assert attempts == [] and results == [] and copper_rows(env) == 0
    with env.admin.connect() as c:
        assert "98765" not in str(c.execute(text("SELECT * FROM market_data_observability_source_checks")).all())


def test_year_zero_dry_run_writes_nothing(env):
    with pytest.raises(job.ImfCopperError):
        run(job.run_import(date(2026, 1, 1), None, dry_run=True, client=year_zero_client(), engine=env.app, now=NOW))
    assert ledger(env) == ([], [], []) and copper_rows(env) == 0


def test_a_malformed_check_after_a_success_becomes_the_latest_evidence(env):
    run(job.run_import(date(2026, 1, 1), None, client=client_for(serve(SERIES)[0]), engine=env.app, now=NOW,
                       clock=clock(at(0, 1), at(0, 2), at(0, 3))))
    assert fetch_latest_source_check(*PAIR, engine=env.app) == SourceCheck(SourceCheckState.SUCCESS, at(0, 1), MAY)
    with pytest.raises(job.ImfCopperError):
        run(job.run_import(date(2026, 1, 1), None, client=year_zero_client(), engine=env.app, now=NOW, clock=clock(at(5, 1))))
    assert fetch_latest_source_check(*PAIR, engine=env.app) == SourceCheck(SourceCheckState.ERROR, at(5, 1))
    checks, attempts, results = ledger(env)
    assert [(c.checked_at, c.state, c.observation_subperiod, c.error_code) for c in checks] == [
        (at(0, 1), "success", 5, None), (at(5, 1), "error", None, "source.invalid_response")]  # the success stays as history
    assert len(attempts) == 1 and attempts[0].source_check_id == checks[0].id  # no attempt for the malformed check
    assert [(r.outcome, r.finished_at) for r in results] == [("success", at(0, 3))]
    assert fetch_ingestion_timestamps(*PAIR, engine=env.app) == IngestionTimestamps(at(0, 2), at(0, 3))
    assert copper_rows(env) == 4
