"""The ERB "Pump and Wholesale Prices" archive importer as a real observability producer: guarded disposable PostgreSQL,
SYNTHETIC media listings, ZIPs and workbooks, no network. Every migration (001-018) is installed in a reset `public` schema
with a throwaway application role (make_env), and the importer runs over a real login as that role (Fuel: SELECT/INSERT;
ledger: SELECT/INSERT)."""

import asyncio
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.jobs import backfill_fuel as job
from app.services.data_freshness import Observation, ObservationId, SourceCheck, SourceCheckState
from app.services.data_observability import IngestionTimestamps, fetch_ingestion_timestamps, fetch_latest_source_check
from app.services.erb_fuel import FuelArchiveError, FuelRow
from app.services.fuel_store import FuelConflictError, save_fuel_prices
from test_application_role_privileges import make_env
from test_fuel import NOW, workbook, zip_of
from test_fuel_observability import ARCHIVE, INVALID_SOURCES, JAN_TO_MAR, URL, archive, serving

UTC = timezone.utc
PAIR = ("fuel.prices.monthly", "erb.pump_wholesale_archive")
OCT = Observation(ObservationId.month(2026, 10))


def at(minute, second=0):
    return datetime(2026, 11, 20, 10, minute, second, tzinfo=UTC)


def clock(*instants):
    queue = list(instants)
    return lambda: queue.pop(0)


def importing(env, start=JAN_TO_MAR[0], end=JAN_TO_MAR[1], *, http=None, events=(), dry_run=False):
    return asyncio.run(job.run_backfill(start, end, dry_run=dry_run, client=http or serving(), engine=env.app, now=NOW,
                                        clock=clock(*events) if events else None))


@pytest.fixture
def env(disposable_database):
    with make_env(disposable_database) as e:
        yield e


def ledger(env):
    with env.admin.connect() as c:
        checks = c.execute(text("SELECT id, dataset_key, source_key, checked_at, state, observation_kind, observation_year, "
                                "observation_subperiod, observation_published_at, error_code "
                                "FROM market_data_observability_source_checks ORDER BY id")).all()
        attempts = c.execute(text("SELECT id, dataset_key, source_key, started_at, source_check_id "
                                  "FROM market_data_observability_ingestion_attempts ORDER BY id")).all()
        results = c.execute(text("SELECT attempt_id, finished_at, outcome, error_code FROM market_data_observability_ingestion_results "
                                 "ORDER BY attempt_id")).all()
    return checks, attempts, results


def fuel_rows(env):
    with env.admin.connect() as c:
        return c.execute(text("SELECT effective_date, product, price_type, price_zmw FROM zambia_fuel_prices "
                              "ORDER BY effective_date, product, price_type")).all()


def test_a_narrow_range_stores_only_the_selection_records_the_archive_latest_then_a_no_op_rerun(env):
    result = importing(env, events=(at(0, 1), at(0, 2), at(0, 3)))
    assert (result["in_range"], result["inserted"]) == (15, 15)
    rows = fuel_rows(env)
    assert sorted({r.effective_date for r in rows}) == [date(2026, 1, 1), date(2026, 2, 1), date(2026, 3, 1)]
    assert fetch_latest_source_check(*PAIR, engine=env.app) == SourceCheck(SourceCheckState.SUCCESS, at(0, 1), OCT)  # not 2026-03
    assert fetch_ingestion_timestamps(*PAIR, engine=env.app) == IngestionTimestamps(at(0, 2), at(0, 3))

    again = importing(env, events=(at(5, 1), at(5, 2), at(5, 3)))
    assert (again["inserted"], again["already_present"]) == (0, 15)
    checks, attempts, results = ledger(env)
    assert [(c.dataset_key, c.source_key, c.checked_at, c.state, c.observation_kind, c.observation_year, c.observation_subperiod,
             c.observation_published_at, c.error_code) for c in checks] == [
        (*PAIR, at(0, 1), "success", "month", 2026, 10, None, None), (*PAIR, at(5, 1), "success", "month", 2026, 10, None, None)]
    assert [(a.dataset_key, a.source_key, a.started_at, a.source_check_id) for a in attempts] == [
        (*PAIR, at(0, 2), checks[0].id), (*PAIR, at(5, 2), checks[1].id)]
    assert [(r.attempt_id, r.finished_at, r.outcome, r.error_code) for r in results] == [
        (attempts[0].id, at(0, 3), "success", None), (attempts[1].id, at(5, 3), "success", None)]  # the no-op is a success
    assert fetch_ingestion_timestamps(*PAIR, engine=env.app) == IngestionTimestamps(at(5, 2), at(5, 3))
    assert fuel_rows(env) == rows


def test_a_latest_month_without_usable_observations_records_the_previous_usable_month(env):
    october = (2026, "October", "-", "junk", 31.857, "-", None)
    importing(env, http=serving(archive(retail=[*ARCHIVE[:9], october])), events=(at(0, 1), at(0, 2), at(0, 3)))
    assert fetch_latest_source_check(*PAIR, engine=env.app) == SourceCheck(SourceCheckState.SUCCESS, at(0, 1),
                                                                           Observation(ObservationId.month(2026, 9)))


def test_a_conflict_rolls_back_fuel_and_keeps_check_attempt_and_store_conflict(env):
    seeded = FuelRow(date(2026, 2, 1), "PETROL", "retail", Decimal("1.50"), "litre")
    save_fuel_prices([seeded], retrieved_at=NOW, source_url=URL, engine=env.admin)
    with pytest.raises(FuelConflictError):
        importing(env, events=(at(0, 1), at(0, 2), at(0, 3)))
    assert [(r.effective_date, r.product, r.price_zmw) for r in fuel_rows(env)] == [(date(2026, 2, 1), "PETROL", Decimal("1.50"))]
    checks, attempts, results = ledger(env)
    assert [(c.state, c.observation_year, c.observation_subperiod) for c in checks] == [("success", 2026, 10)]
    assert attempts[0].source_check_id == checks[0].id
    assert [(r.finished_at, r.outcome, r.error_code) for r in results] == [(at(0, 3), "error", "store.conflict")]
    assert fetch_ingestion_timestamps(*PAIR, engine=env.app) == IngestionTimestamps(at(0, 2), None)
    with env.admin.connect() as c:  # no price, value or URL reaches the ledger: no such column, no Decimal, no source URL
        for table in ("market_data_observability_source_checks", "market_data_observability_ingestion_attempts",
                      "market_data_observability_ingestion_results"):
            found = c.execute(text(f"SELECT * FROM {table}"))
            assert not [k for k in found.keys() if "price" in k or "value" in k or "url" in k], table
            cells = [v for r in found.all() for v in r]
            assert not [v for v in cells if isinstance(v, Decimal)] and "erb.org.zm" not in repr(cells)


@pytest.mark.parametrize("name", ["malformed-json", "malformed-date", "member-corrupt-deflate", "all-unusable",
                                  "ambiguous-newest-archive", "outer-bad-utf8-name", "inner-bad-utf8-name"])
def test_source_errors_are_recorded_without_attempts_or_fuel_rows(env, name):
    with pytest.raises(FuelArchiveError):
        importing(env, http=INVALID_SOURCES[name](), events=(at(0, 1),))
    checks, attempts, results = ledger(env)
    assert [(c.checked_at, c.state, c.observation_kind, c.observation_year, c.observation_published_at, c.error_code)
            for c in checks] == [(at(0, 1), "error", None, None, None, "source.invalid_response")]
    assert attempts == [] and results == [] and fuel_rows(env) == []
    with pytest.raises(FuelArchiveError):  # the same source in a dry run: it still fails, and records nothing more
        importing(env, http=INVALID_SOURCES[name](), dry_run=True)
    assert len(ledger(env)[0]) == 1


def test_a_large_general_value_is_stored_exactly_with_a_normal_lifecycle(env):
    october = (2026, "October", 1e26, 33.27, 29.76, 31.85, 33.27)
    xlsx = workbook(retail=[*ARCHIVE[:9], october], fmt="General")
    result = importing(env, date(2026, 10, 1), date(2026, 10, 31), http=serving(zip_of({"x.xlsx": xlsx})),
                       events=(at(0, 1), at(0, 2), at(0, 3)))
    assert result["inserted"] == 5
    stored = {r.product: r.price_zmw for r in fuel_rows(env)}
    assert stored["PETROL"] == Decimal("100000000000000000000000000.00") and stored["DIESEL"] == Decimal("33.27")
    checks, attempts, results = ledger(env)
    assert [(c.state, c.observation_year, c.observation_subperiod) for c in checks] == [("success", 2026, 10)]
    assert [(r.outcome, r.error_code) for r in results] == [("success", None)] and attempts[0].source_check_id == checks[0].id


def test_a_source_failure_after_a_success_becomes_the_latest_evidence(env):
    importing(env, events=(at(0, 1), at(0, 2), at(0, 3)))
    before = fuel_rows(env)
    with pytest.raises(FuelArchiveError):
        importing(env, http=serving(zip_of({"x.xlsx": b"PK\x03\x04 corrupt"})), events=(at(5, 1),))
    assert fetch_latest_source_check(*PAIR, engine=env.app) == SourceCheck(SourceCheckState.ERROR, at(5, 1))
    checks, attempts, results = ledger(env)
    assert [(c.checked_at, c.state, c.observation_year, c.observation_subperiod, c.error_code) for c in checks] == [
        (at(0, 1), "success", 2026, 10, None), (at(5, 1), "error", None, None, "source.invalid_response")]  # success kept
    assert len(attempts) == 1 and attempts[0].source_check_id == checks[0].id and len(results) == 1
    assert fuel_rows(env) == before and len(before) == 15


def test_range_errors_record_nothing_and_an_empty_selection_records_only_the_success(env):
    for start, end in [(date(2026, 3, 1), date(2026, 1, 1)), (date(2026, 1, 1), date(2026, 12, 1))]:
        with pytest.raises(ValueError):
            importing(env, start, end)  # before any request: nothing recorded
    assert ledger(env) == ([], [], [])
    result = importing(env, date(2025, 1, 1), date(2025, 12, 31), events=(at(1, 1),))
    assert result["in_range"] == 0
    checks, attempts, results = ledger(env)
    assert [(c.checked_at, c.state, c.observation_year, c.observation_subperiod) for c in checks] == [(at(1, 1), "success", 2026, 10)]
    assert attempts == [] and results == [] and fuel_rows(env) == []


def test_dry_run_leaves_the_ledger_and_fuel_untouched(env):
    assert importing(env, dry_run=True)["in_range"] == 15
    with pytest.raises(FuelArchiveError):
        importing(env, http=serving(b"garbage"), dry_run=True)
    assert ledger(env) == ([], [], []) and fuel_rows(env) == []
    assert fetch_latest_source_check(*PAIR, engine=env.app) == SourceCheck(SourceCheckState.NEVER_CHECKED)
