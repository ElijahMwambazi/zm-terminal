"""The World Bank Pink Sheet Brent/WTI monthly importer as a real observability producer: guarded disposable PostgreSQL, SYNTHETIC
discovery HTML and workbooks, no network. Every migration (001-018) is installed in a reset `public` schema with a throwaway
application role (make_env), and the importer runs over a real login as that role (Oil: SELECT/INSERT; ledger: SELECT/INSERT)."""

import asyncio
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.jobs import backfill_oil as job
from app.schemas.oil import OilPoint
from app.services.data_freshness import Observation, ObservationId, SourceCheck, SourceCheckState
from app.services.data_observability import IngestionTimestamps, fetch_ingestion_timestamps, fetch_latest_source_check
from app.services.oil_store import OilConflictError, save_oil_observations
from app.services.worldbank_oil import WorldBankOilError
from test_application_role_privileges import make_env
from test_oil import NOW, WORKBOOK_URL, make_rows, mock_client, serving, workbook
from test_oil_observability import LAZY, cell_xml_workbook, redirecting_to

UTC = timezone.utc
PAIR = ("oil.benchmarks.monthly", "worldbank.pink_sheet")
OCT = Observation(ObservationId.month(2026, 10))


def at(minute, second=0):
    return datetime(2026, 11, 14, 10, minute, second, tzinfo=UTC)


def clock(*instants):
    queue = list(instants)
    return lambda: queue.pop(0)


def importing(env, start=date(2026, 1, 1), end=date(2026, 3, 1), *, book=None, http=None, events=(), dry_run=False):
    return asyncio.run(job.run_import(start, end, dry_run=dry_run, client=http or mock_client(serving(book=book)), engine=env.app,
                                      now=NOW, clock=clock(*events) if events else None))


@pytest.fixture
def env(disposable_database):
    with make_env(disposable_database) as e:
        yield e


def ledger(env):
    with env.admin.connect() as c:
        checks = c.execute(text("SELECT id, dataset_key, source_key, checked_at, state, observation_kind, observation_year, observation_subperiod, "
                                "observation_published_at, error_code FROM market_data_observability_source_checks ORDER BY id")).all()
        attempts = c.execute(text("SELECT id, dataset_key, source_key, started_at, source_check_id "
                                  "FROM market_data_observability_ingestion_attempts ORDER BY id")).all()
        results = c.execute(text("SELECT attempt_id, finished_at, outcome, error_code FROM market_data_observability_ingestion_results "
                                 "ORDER BY attempt_id")).all()
    return checks, attempts, results


def oil_rows(env):
    with env.admin.connect() as c:
        return c.execute(text("SELECT benchmark, period_start, value, publication_date FROM global_oil_prices "
                              "ORDER BY period_start, benchmark")).all()


def test_a_narrow_range_stores_only_the_selection_records_the_source_latest_then_a_no_op_rerun(env):
    result = importing(env, events=(at(0, 1), at(0, 2), at(0, 3)))
    assert (result["selected"], result["inserted"]) == (6, 6)
    rows = oil_rows(env)
    assert sorted({r.period_start for r in rows}) == [date(2026, 1, 1), date(2026, 2, 1), date(2026, 3, 1)]
    assert {r.publication_date for r in rows} == {date(2026, 11, 3)}  # the workbook date stays Oil provenance
    assert fetch_latest_source_check(*PAIR, engine=env.app) == SourceCheck(SourceCheckState.SUCCESS, at(0, 1), OCT)  # not 2026-03
    assert fetch_ingestion_timestamps(*PAIR, engine=env.app) == IngestionTimestamps(at(0, 2), at(0, 3))

    again = importing(env, events=(at(5, 1), at(5, 2), at(5, 3)))
    assert (again["inserted"], again["already_present"]) == (0, 6)
    checks, attempts, results = ledger(env)
    assert [(c.dataset_key, c.source_key, c.checked_at, c.state, c.observation_kind, c.observation_year, c.observation_subperiod,
             c.observation_published_at, c.error_code) for c in checks] == [
        (*PAIR, at(0, 1), "success", "month", 2026, 10, None, None), (*PAIR, at(5, 1), "success", "month", 2026, 10, None, None)]
    assert [(a.dataset_key, a.source_key, a.started_at, a.source_check_id) for a in attempts] == [
        (*PAIR, at(0, 2), checks[0].id), (*PAIR, at(5, 2), checks[1].id)]
    assert [(r.attempt_id, r.finished_at, r.outcome, r.error_code) for r in results] == [
        (attempts[0].id, at(0, 3), "success", None), (attempts[1].id, at(5, 3), "success", None)]  # the no-op is a success
    assert fetch_ingestion_timestamps(*PAIR, engine=env.app) == IngestionTimestamps(at(5, 2), at(5, 3))
    assert oil_rows(env) == rows


def test_both_benchmarks_missing_in_the_newest_row_records_the_previous_published_month(env):
    importing(env, book=workbook(make_rows(**{"2026M10": ("…", "…")})), events=(at(0, 1), at(0, 2), at(0, 3)))
    assert fetch_latest_source_check(*PAIR, engine=env.app) == SourceCheck(SourceCheckState.SUCCESS, at(0, 1),
                                                                           Observation(ObservationId.month(2026, 9)))


def test_a_conflict_rolls_back_oil_and_keeps_check_attempt_and_store_conflict(env):
    seeded = OilPoint(benchmark="BRENT", period_start=date(2026, 2, 1), period_end=date(2026, 2, 28), value=Decimal("1.5"))
    save_oil_observations([seeded], publication_date=date(2026, 3, 3), source_url=WORKBOOK_URL, retrieved_at=NOW, engine=env.admin)
    with pytest.raises(OilConflictError):
        importing(env, events=(at(0, 1), at(0, 2), at(0, 3)))
    assert [(r.benchmark, r.period_start, r.value) for r in oil_rows(env)] == [("BRENT", date(2026, 2, 1), Decimal("1.5"))]
    checks, attempts, results = ledger(env)
    assert [(c.state, c.observation_year, c.observation_subperiod) for c in checks] == [("success", 2026, 10)]
    assert attempts[0].source_check_id == checks[0].id
    assert [(r.finished_at, r.outcome, r.error_code) for r in results] == [(at(0, 3), "error", "store.conflict")]
    assert fetch_ingestion_timestamps(*PAIR, engine=env.app) == IngestionTimestamps(at(0, 2), None)
    with env.admin.connect() as c:  # no price, value or URL reaches the ledger: no such column, no Decimal, no source URL
        tables = ("market_data_observability_source_checks", "market_data_observability_ingestion_attempts",
                  "market_data_observability_ingestion_results")
        for table in tables:
            found = c.execute(text(f"SELECT * FROM {table}"))
            assert not [k for k in found.keys() if "price" in k or "value" in k or "url" in k], table
            cells = [v for r in found.all() for v in r]
            assert not [v for v in cells if isinstance(v, Decimal)] and "worldbank.org" not in repr(cells)


def test_source_errors_are_recorded_without_attempts_or_oil_rows(env):
    for minute, book in enumerate([b"not a zip", workbook(brent="Crude oil, Brent (Europe)"),
                                   workbook([("2026M10", "j", "…", "j", "…", "j")])]):
        with pytest.raises(WorldBankOilError):
            importing(env, book=book, events=(at(minute, 1),))
    checks, attempts, results = ledger(env)
    assert [(c.checked_at, c.state, c.observation_kind, c.error_code) for c in checks] == [
        (at(m, 1), "error", None, "source.invalid_response") for m in range(3)]
    assert attempts == [] and results == [] and oil_rows(env) == []


@pytest.mark.parametrize("http", [
    lambda: mock_client(serving(book=cell_xml_workbook(LAZY["not-a-number"]))),
    lambda: mock_client(serving(book=cell_xml_workbook(LAZY["5001-digits"]))),
    lambda: redirecting_to("https://["),
    lambda: redirecting_to("//["),
], ids=["lazy-not-a-number", "lazy-5001-digits", "redirect-https-bracket", "redirect-relative-bracket"])
def test_lazily_undecodable_cells_and_unresolvable_redirects_are_recorded_as_invalid_responses(env, http):
    with pytest.raises(WorldBankOilError):
        importing(env, http=http(), events=(at(0, 1),))
    checks, attempts, results = ledger(env)
    assert [(c.checked_at, c.state, c.observation_kind, c.observation_year, c.observation_subperiod, c.observation_published_at,
             c.error_code) for c in checks] == [(at(0, 1), "error", None, None, None, None, "source.invalid_response")]
    assert attempts == [] and results == [] and oil_rows(env) == []
    with pytest.raises(WorldBankOilError):  # the same source in a dry run: it still fails, and records nothing more
        importing(env, http=http(), dry_run=True)
    assert len(ledger(env)[0]) == 1


def test_a_source_failure_after_a_success_becomes_the_latest_evidence(env):
    importing(env, events=(at(0, 1), at(0, 2), at(0, 3)))
    before = oil_rows(env)
    with pytest.raises(WorldBankOilError):
        importing(env, book=b"PK\x03\x04 corrupt", events=(at(5, 1),))
    assert fetch_latest_source_check(*PAIR, engine=env.app) == SourceCheck(SourceCheckState.ERROR, at(5, 1))
    checks, attempts, results = ledger(env)
    assert [(c.checked_at, c.state, c.observation_year, c.observation_subperiod, c.error_code) for c in checks] == [
        (at(0, 1), "success", 2026, 10, None), (at(5, 1), "error", None, None, "source.invalid_response")]  # success kept
    assert len(attempts) == 1 and attempts[0].source_check_id == checks[0].id and len(results) == 1
    assert oil_rows(env) == before and len(before) == 6


def test_range_errors_and_empty_selections_start_no_attempt(env):
    with pytest.raises(job.BackfillError):
        importing(env, date(2026, 3, 1), date(2026, 1, 1))  # before any request: nothing recorded
    assert ledger(env) == ([], [], [])
    with pytest.raises(job.BackfillError):
        importing(env, date(2026, 12, 1), None, events=(at(1, 1),))  # after the parse: the source check stands
    result = importing(env, date(2026, 2, 1), date(2026, 2, 1), book=workbook(make_rows(**{"2026M02": ("…", "…")})),
                       events=(at(2, 1),))
    assert result["selected"] == 0
    checks, attempts, results = ledger(env)
    assert [(c.checked_at, c.state, c.observation_year, c.observation_subperiod) for c in checks] == [
        (at(1, 1), "success", 2026, 10), (at(2, 1), "success", 2026, 10)]
    assert attempts == [] and results == [] and oil_rows(env) == []


def test_dry_run_leaves_the_ledger_and_oil_untouched(env):
    assert importing(env, dry_run=True)["selected"] == 6
    with pytest.raises(WorldBankOilError):
        importing(env, book=b"not a zip", dry_run=True)
    assert ledger(env) == ([], [], []) and oil_rows(env) == []
    assert fetch_latest_source_check(*PAIR, engine=env.app) == SourceCheck(SourceCheckState.NEVER_CHECKED)
