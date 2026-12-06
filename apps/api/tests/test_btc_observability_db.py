"""The Bitstamp BTC/USD daily importer as a real observability producer: guarded disposable PostgreSQL, SYNTHETIC Bitstamp responses,
no network. Every migration (001-018) is installed in a reset `public` schema with a throwaway application role (make_env), and the
importer runs over a real login as that role (BTC: SELECT/INSERT/UPDATE; ledger: SELECT/INSERT only)."""

import asyncio
from datetime import date, datetime, timezone
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import text

from app.jobs import backfill_btc as job
from app.services.bitstamp_btc import BitstampError
from app.services.btc_store import BtcConflictError, save_daily_candles
from app.services.data_freshness import Observation, ObservationId, SourceCheck, SourceCheckState
from app.services.data_observability import IngestionTimestamps, fetch_ingestion_timestamps, fetch_latest_source_check
from test_application_role_privileges import make_env, one
from test_btc import at_day, candle_row, client_for, dc, envelope, paged_handler

UTC = timezone.utc
NOW = at_day(5)  # newest completed UTC day: 2026-01-05
ROWS = [candle_row(n) for n in range(5)]
PAIR = ("btc.usd.daily", "bitstamp.ohlc")
JAN5 = Observation(ObservationId.day(date(2026, 1, 5)))


def at(minute, second=0):
    return datetime(2026, 1, 6, 6, minute, second, tzinfo=UTC)


def clock(*instants):
    queue = list(instants)
    return lambda: queue.pop(0)


def run(coro):
    return asyncio.run(coro)


def source(pages=(ROWS,)):
    return client_for(paged_handler(list(pages), []))


def importing(env, start=date(2026, 1, 1), end=None, *, client=None, events=(), dry_run=False):
    return run(job.run_import(start, end, dry_run=dry_run, client=client or source(), engine=env.app, now=NOW, delay=0,
                              clock=clock(*events) if events else None))


@pytest.fixture
def env(disposable_database):
    with make_env(disposable_database) as e:
        yield e


def ledger(env):
    with env.admin.connect() as c:
        checks = c.execute(text("SELECT id, dataset_key, source_key, checked_at, state, observation_kind, observation_date, "
                                "observation_published_at, error_code FROM market_data_observability_source_checks ORDER BY id")).all()
        attempts = c.execute(text("SELECT id, dataset_key, source_key, started_at, source_check_id "
                                  "FROM market_data_observability_ingestion_attempts ORDER BY id")).all()
        results = c.execute(text("SELECT attempt_id, finished_at, outcome, error_code FROM market_data_observability_ingestion_results "
                                 "ORDER BY attempt_id")).all()
    return checks, attempts, results


def btc_rows(env):
    with env.admin.connect() as c:
        return c.execute(text("SELECT (candle_open_at AT TIME ZONE 'UTC')::date, close FROM btc_usd_daily ORDER BY 1")).all()


def test_narrow_to_stores_only_the_selection_but_records_the_source_latest_then_a_no_op_rerun(env):
    result = importing(env, date(2026, 1, 1), date(2026, 1, 2), events=(at(0, 1), at(0, 2), at(0, 3)))
    assert (result["candles"], result["inserted"], result["last"]) == (2, 2, "2026-01-02")
    assert [r[0] for r in btc_rows(env)] == [date(2026, 1, 1), date(2026, 1, 2)]
    assert fetch_latest_source_check(*PAIR, engine=env.app) == SourceCheck(SourceCheckState.SUCCESS, at(0, 1), JAN5)  # not 01-02
    assert fetch_ingestion_timestamps(*PAIR, engine=env.app) == IngestionTimestamps(at(0, 2), at(0, 3))

    again = importing(env, date(2026, 1, 1), date(2026, 1, 2), events=(at(5, 1), at(5, 2), at(5, 3)))
    assert (again["inserted"], again["already_present"]) == (0, 2)
    checks, attempts, results = ledger(env)
    assert [(c.dataset_key, c.source_key, c.checked_at, c.state, c.observation_kind, c.observation_date, c.observation_published_at,
             c.error_code) for c in checks] == [(*PAIR, at(0, 1), "success", "date", date(2026, 1, 5), None, None),
                                                (*PAIR, at(5, 1), "success", "date", date(2026, 1, 5), None, None)]
    assert [(a.dataset_key, a.source_key, a.started_at, a.source_check_id) for a in attempts] == [
        (*PAIR, at(0, 2), checks[0].id), (*PAIR, at(5, 2), checks[1].id)]
    assert [(r.attempt_id, r.finished_at, r.outcome, r.error_code) for r in results] == [
        (attempts[0].id, at(0, 3), "success", None), (attempts[1].id, at(5, 3), "success", None)]  # the no-op is a success
    assert fetch_ingestion_timestamps(*PAIR, engine=env.app) == IngestionTimestamps(at(5, 2), at(5, 3))


def test_a_multi_page_full_import_records_the_newest_completed_day(env):
    result = importing(env, client=source([ROWS[:2], ROWS[2:4], ROWS[4:]]), events=(at(0, 1), at(0, 2), at(0, 3)))
    assert (result["pages"], result["inserted"]) == (3, 5)
    assert fetch_latest_source_check(*PAIR, engine=env.app).latest_observation == JAN5


def test_a_conflict_rolls_back_btc_and_keeps_check_attempt_and_store_conflict(env):
    save_daily_candles([dc(1, c="99.00")], retrieved_at=NOW, engine=env.admin)  # a stored candle that differs from the source
    with pytest.raises(BtcConflictError) as raised:
        importing(env, events=(at(0, 1), at(0, 2), at(0, 3)))
    assert "2026-01-02" in str(raised.value) and "105" not in str(raised.value)
    assert btc_rows(env) == [(date(2026, 1, 2), Decimal("99.00"))]  # nothing else written: the store rolled back
    checks, attempts, results = ledger(env)
    assert [(c.state, c.observation_date) for c in checks] == [("success", date(2026, 1, 5))]
    assert attempts[0].source_check_id == checks[0].id
    assert [(r.finished_at, r.outcome, r.error_code) for r in results] == [(at(0, 3), "error", "store.conflict")]
    assert fetch_ingestion_timestamps(*PAIR, engine=env.app) == IngestionTimestamps(at(0, 2), None)
    with env.admin.connect() as c:
        dump = str(c.execute(text("SELECT * FROM market_data_observability_source_checks")).all()) + \
            str(c.execute(text("SELECT * FROM market_data_observability_ingestion_results")).all())
    assert "105" not in dump and "99.00" not in dump and "bitstamp.net" not in dump


def test_source_errors_are_recorded_without_attempts_or_btc_rows(env):
    with pytest.raises(httpx.HTTPStatusError):
        importing(env, client=client_for(lambda r: httpx.Response(503, text="upstream body")), events=(at(0, 1),))
    with pytest.raises(BitstampError):
        importing(env, client=source([ROWS[:3], []]), events=(at(1, 1),))  # pagination stops before the newest completed day
    with pytest.raises(BitstampError):
        importing(env, client=client_for(lambda r: httpx.Response(200, content=b"{not json", headers={"content-type": "application/json"})),
                  events=(at(2, 1),))
    checks, attempts, results = ledger(env)
    assert [(c.checked_at, c.state, c.observation_kind, c.error_code) for c in checks] == [
        (at(0, 1), "error", None, "source.http_error"), (at(1, 1), "error", None, "source.invalid_response"),
        (at(2, 1), "error", None, "source.invalid_response")]
    assert attempts == [] and results == [] and btc_rows(env) == []
    assert fetch_ingestion_timestamps(*PAIR, engine=env.app) == IngestionTimestamps(None, None)


def test_a_source_failure_after_a_success_becomes_the_latest_evidence(env):
    importing(env, events=(at(0, 1), at(0, 2), at(0, 3)))
    assert fetch_latest_source_check(*PAIR, engine=env.app) == SourceCheck(SourceCheckState.SUCCESS, at(0, 1), JAN5)
    before = btc_rows(env)
    with pytest.raises(BitstampError):
        importing(env, client=source([ROWS[:2], []]), events=(at(5, 1),))
    assert fetch_latest_source_check(*PAIR, engine=env.app) == SourceCheck(SourceCheckState.ERROR, at(5, 1))
    checks, attempts, results = ledger(env)
    assert [(c.checked_at, c.state, c.observation_date, c.error_code) for c in checks] == [
        (at(0, 1), "success", date(2026, 1, 5), None), (at(5, 1), "error", None, "source.invalid_response")]  # success kept
    assert len(attempts) == 1 and attempts[0].source_check_id == checks[0].id and len(results) == 1
    assert btc_rows(env) == before and len(before) == 5


def test_no_request_and_empty_selection_paths(env):
    result = importing(env, date(2026, 1, 6), None)  # after the newest completed day: no request, so no check
    assert result["pages"] == 0
    assert ledger(env) == ([], [], [])
    gappy = [candle_row(3), candle_row(4)]
    result = importing(env, date(2026, 1, 2), date(2026, 1, 3), client=source([gappy]), events=(at(1, 1),))
    assert (result["pages"], result["candles"]) == (1, 0)
    checks, attempts, results = ledger(env)
    assert [(c.state, c.observation_date) for c in checks] == [("success", date(2026, 1, 5))] and attempts == [] and results == []
    assert btc_rows(env) == []


def test_dry_run_leaves_the_ledger_and_btc_untouched(env):
    assert importing(env, dry_run=True)["candles"] == 5
    with pytest.raises(BitstampError):
        importing(env, client=source([ROWS[:2], []]), dry_run=True)
    assert ledger(env) == ([], [], []) and btc_rows(env) == []
    assert fetch_latest_source_check(*PAIR, engine=env.app) == SourceCheck(SourceCheckState.NEVER_CHECKED)
