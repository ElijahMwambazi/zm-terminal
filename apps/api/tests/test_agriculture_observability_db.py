"""The Ministry of Agriculture market-bulletin importer as a real observability producer: guarded disposable PostgreSQL,
SYNTHETIC media listings and locally generated PDFs, no network. Every migration is installed in a reset `public` schema with a
throwaway application role (make_env), and the importer runs over a real login as that role (Agriculture: SELECT/INSERT;
ledger: SELECT/INSERT)."""

import asyncio
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import text

from app.jobs import backfill_agriculture as job
from app.services import moa_agriculture
from app.services.agriculture_store import AgricultureConflictError, save_agriculture_prices
from app.services.data_freshness import Observation, ObservationId, SourceCheck, SourceCheckState
from app.services.data_observability import IngestionTimestamps, fetch_ingestion_timestamps, fetch_latest_source_check
from app.services.moa_agriculture import AgricultureSourceError, UnsupportedLayoutError
from test_agriculture import NOW
from test_agriculture_observability import (APR, APR_TO_JUN, APR_URL, COLLECTION, CURRENT_MONTH, FUTURE_MONTH, INVALID_SOURCES,
                                            MAR, NEWER_UNSUPPORTED, REMEDIATION_FAILURES, REPORT, SAME_DATE_UNSUPPORTED, bulletin,
                                            layout_b, redirect_to, serving, two_page_serving)
from test_application_role_privileges import make_env

UTC = timezone.utc
PAIR = ("agriculture.maize_soya.monthly", "moa.market_bulletins")
JAN_2026 = Observation(ObservationId.month(2026, 1))


def at(minute, second=0):
    return datetime(2026, 11, 20, 10, minute, second, tzinfo=UTC)


def clock(*instants):
    queue = list(instants)
    return lambda: queue.pop(0)


def importing(env, start=APR_TO_JUN[0], end=APR_TO_JUN[1], *, http=None, events=(), dry_run=False, now=NOW):
    return asyncio.run(job.run_backfill(start, end, dry_run=dry_run, client=http or serving(), engine=env.app, now=now,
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


def agriculture_rows(env):
    with env.admin.connect() as c:
        return c.execute(text("SELECT commodity, period_start, source_price, publication_date FROM zambia_agricultural_prices "
                              "ORDER BY period_start, commodity")).all()


def summary(checks):
    return [(c.dataset_key, c.source_key, c.checked_at, c.state, c.observation_kind, c.observation_year, c.observation_subperiod,
             c.observation_published_at, c.error_code) for c in checks]


def test_a_narrow_range_stores_only_the_selection_records_the_collection_latest_then_a_no_op_rerun(env):
    result = importing(env, events=(at(0, 1), at(0, 2), at(0, 3)))
    assert (result["documents_unsupported"], result["in_range"], result["inserted"]) == (1, 6, 6)  # the old ZMK layout is tolerated
    rows = agriculture_rows(env)
    assert sorted({r.period_start for r in rows}) == [date(2025, 4, 1), date(2025, 5, 1), date(2025, 6, 1)]
    assert {r.commodity for r in rows} == {"MAIZE", "SOYA_BEANS"} and all(type(r.source_price) is Decimal for r in rows)
    assert fetch_latest_source_check(*PAIR, engine=env.app) == SourceCheck(SourceCheckState.SUCCESS, at(0, 1), JAN_2026)  # not 2025-06
    assert fetch_ingestion_timestamps(*PAIR, engine=env.app) == IngestionTimestamps(at(0, 2), at(0, 3))

    again = importing(env, events=(at(5, 1), at(5, 2), at(5, 3)))
    assert (again["inserted"], again["already_present"]) == (0, 6)
    checks, attempts, results = ledger(env)
    assert summary(checks) == [(*PAIR, at(0, 1), "success", "month", 2026, 1, None, None),
                               (*PAIR, at(5, 1), "success", "month", 2026, 1, None, None)]  # MONTH identity, published_at NULL
    assert [(a.dataset_key, a.source_key, a.started_at, a.source_check_id) for a in attempts] == [
        (*PAIR, at(0, 2), checks[0].id), (*PAIR, at(5, 2), checks[1].id)]
    assert [(r.attempt_id, r.finished_at, r.outcome, r.error_code) for r in results] == [
        (attempts[0].id, at(0, 3), "success", None), (attempts[1].id, at(5, 3), "success", None)]  # the no-op is a success
    assert agriculture_rows(env) == rows


@pytest.mark.parametrize("collection", [[*COLLECTION, NEWER_UNSUPPORTED], [MAR, APR, SAME_DATE_UNSUPPORTED]],
                         ids=["newer-unsupported", "same-date-unsupported"])
def test_unsupported_content_at_the_current_vintage_records_unsupported_layout(env, collection):
    with pytest.raises(UnsupportedLayoutError):
        importing(env, http=serving(collection), events=(at(0, 1),))
    checks, attempts, results = ledger(env)
    assert summary(checks) == [(*PAIR, at(0, 1), "error", None, None, None, None, "source.unsupported_layout")]
    assert attempts == [] and results == [] and agriculture_rows(env) == []
    assert fetch_latest_source_check(*PAIR, engine=env.app) == SourceCheck(SourceCheckState.ERROR, at(0, 1))


def test_a_prior_success_then_a_newer_unsupported_bulletin_makes_the_error_the_latest_evidence(env):
    importing(env, events=(at(0, 1), at(0, 2), at(0, 3)))
    before = agriculture_rows(env)
    assert fetch_latest_source_check(*PAIR, engine=env.app) == SourceCheck(SourceCheckState.SUCCESS, at(0, 1), JAN_2026)
    with pytest.raises(UnsupportedLayoutError):
        importing(env, http=serving([*COLLECTION, NEWER_UNSUPPORTED]), events=(at(5, 1),))
    assert fetch_latest_source_check(*PAIR, engine=env.app) == SourceCheck(SourceCheckState.ERROR, at(5, 1))  # not Jan 2026
    checks, attempts, results = ledger(env)
    assert summary(checks) == [(*PAIR, at(0, 1), "success", "month", 2026, 1, None, None),  # the earlier success is kept
                               (*PAIR, at(5, 1), "error", None, None, None, None, "source.unsupported_layout")]
    assert len(attempts) == 1 and attempts[0].source_check_id == checks[0].id and len(results) == 1
    assert agriculture_rows(env) == before and len(before) == 6


def test_a_conflict_rolls_back_agriculture_and_keeps_check_attempt_and_store_conflict(env):
    rows = moa_agriculture.parse_layout_b_text(layout_b(2025, 4), publication_date=date(2026, 5, 21), source_url=APR_URL,
                                               retrieved_at=NOW)
    seeded = replace(next(r for r in rows if r.commodity == "MAIZE" and r.period_start == date(2025, 5, 1)),
                     source_price=Decimal("1.50"), normalized_zmw_per_kg=Decimal("1.50"))
    save_agriculture_prices([seeded], engine=env.admin)
    with pytest.raises(AgricultureConflictError):
        importing(env, events=(at(0, 1), at(0, 2), at(0, 3)))
    assert [(r.commodity, r.period_start, r.source_price) for r in agriculture_rows(env)] == [
        ("MAIZE", date(2025, 5, 1), Decimal("1.50"))]  # the whole batch rolled back
    checks, attempts, results = ledger(env)
    assert [(c.state, c.observation_year, c.observation_subperiod) for c in checks] == [("success", 2026, 1)]
    assert attempts[0].source_check_id == checks[0].id
    assert [(r.finished_at, r.outcome, r.error_code) for r in results] == [(at(0, 3), "error", "store.conflict")]
    with env.admin.connect() as c:  # no price, value or URL reaches the ledger
        for table in ("market_data_observability_source_checks", "market_data_observability_ingestion_attempts",
                      "market_data_observability_ingestion_results"):
            found = c.execute(text(f"SELECT * FROM {table}"))
            assert not [k for k in found.keys() if "price" in k or "value" in k or "url" in k], table
            cells = [v for r in found.all() for v in r]
            assert not [v for v in cells if isinstance(v, Decimal)] and "agriculture.gov.zm" not in repr(cells)


CONFLICTING = bulletin(MAR["url"], MAR["date"], layout_b(2025, 3, override={("MAIZE", date(2025, 6, 1)): Decimal("99.99")}))


@pytest.mark.parametrize("name", ["malformed-json", "empty-collection", "malformed-pdf", "invalid-calendar-period", "conflicting"])
def test_invalid_sources_are_recorded_without_attempts_or_agriculture_rows(env, name):
    source = (lambda: serving([CONFLICTING, APR])) if name == "conflicting" else INVALID_SOURCES[name]
    with pytest.raises(AgricultureSourceError) as raised:
        importing(env, http=source(), events=(at(0, 1),))
    assert not isinstance(raised.value, UnsupportedLayoutError)
    checks, attempts, results = ledger(env)
    assert summary(checks) == [(*PAIR, at(0, 1), "error", None, None, None, None, "source.invalid_response")]
    assert attempts == [] and results == [] and agriculture_rows(env) == []
    with pytest.raises(AgricultureSourceError):  # the same source in a dry run: it still fails, and records nothing more
        importing(env, http=source(), dry_run=True)
    assert len(ledger(env)[0]) == 1


def test_range_errors_record_nothing_and_an_empty_selection_records_only_the_success(env):
    for start, end in [(date(2025, 6, 1), date(2025, 4, 1)), (date(2026, 1, 1), date(2026, 12, 1))]:
        with pytest.raises(ValueError):
            importing(env, start, end)  # before any request: nothing recorded
    assert ledger(env) == ([], [], [])
    result = importing(env, date(2024, 1, 1), date(2024, 12, 1), events=(at(1, 1),))
    assert result["in_range"] == 0
    checks, attempts, results = ledger(env)
    assert summary(checks) == [(*PAIR, at(1, 1), "success", "month", 2026, 1, None, None)]
    assert attempts == [] and results == [] and agriculture_rows(env) == []


def test_a_rerun_after_a_missing_terminal_result_completes_a_new_lifecycle_and_leaves_the_open_attempt(env, monkeypatch):
    real = job.finish_ingestion_attempt

    def ledger_down(*a, **k):
        raise RuntimeError("ledger down")
    monkeypatch.setattr(job, "finish_ingestion_attempt", ledger_down)
    with pytest.raises(RuntimeError, match="ledger down"):
        importing(env, events=(at(0, 1), at(0, 2), at(0, 3)))
    assert len(agriculture_rows(env)) == 6  # committed; nothing compensated
    assert fetch_ingestion_timestamps(*PAIR, engine=env.app) == IngestionTimestamps(at(0, 2), None)

    monkeypatch.setattr(job, "finish_ingestion_attempt", real)
    again = importing(env, events=(at(5, 1), at(5, 2), at(5, 3)))
    assert (again["inserted"], again["already_present"]) == (0, 6)
    checks, attempts, results = ledger(env)
    assert len(checks) == 2 and [a.source_check_id for a in attempts] == [checks[0].id, checks[1].id]
    assert [(r.attempt_id, r.outcome) for r in results] == [(attempts[1].id, "success")]  # the first attempt stays open
    assert fetch_ingestion_timestamps(*PAIR, engine=env.app) == IngestionTimestamps(at(5, 2), at(5, 3))


def test_dry_run_leaves_the_ledger_and_agriculture_untouched(env):
    assert importing(env, dry_run=True)["in_range"] == 6
    with pytest.raises(UnsupportedLayoutError):
        importing(env, http=serving([*COLLECTION, NEWER_UNSUPPORTED]), dry_run=True)
    assert ledger(env) == ([], [], []) and agriculture_rows(env) == []
    assert fetch_latest_source_check(*PAIR, engine=env.app) == SourceCheck(SourceCheckState.NEVER_CHECKED)


# ===================================================================================== remediation (independent review)
@pytest.mark.parametrize("name", ["premature-termination", "repeated-page", "total-changes-between-pages",
                                  "excessive-pagination", "json-int-limit", "conflicting-upload-dates", "future-observation",
                                  "year-9999", "unfetchable-nul-only", "unfetchable-surrogate-only",
                                  "unfetchable-nul-beside-valid", "unfetchable-surrogate-beside-valid-older",
                                  "unfetchable-nul-after-extension-beside-valid",
                                  "unfetchable-lone-surrogate-inside-extension-beside-valid",
                                  "unfetchable-nul-upload-prefix-beside-valid"])
def test_remediated_source_failures_record_one_invalid_response_and_mutate_nothing(env, name):
    importing(env, events=(at(0, 1), at(0, 2), at(0, 3)))  # an earlier good import: rows that must stay untouched
    before = agriculture_rows(env)
    with pytest.raises(AgricultureSourceError) as raised:
        importing(env, http=REMEDIATION_FAILURES[name](), events=(at(5, 1),))
    assert not isinstance(raised.value, UnsupportedLayoutError)
    checks, attempts, results = ledger(env)
    assert summary(checks)[1:] == [(*PAIR, at(5, 1), "error", None, None, None, None, "source.invalid_response")]
    assert len(attempts) == len(results) == 1 and agriculture_rows(env) == before
    assert fetch_latest_source_check(*PAIR, engine=env.app) == SourceCheck(SourceCheckState.ERROR, at(5, 1))


def test_a_two_page_listing_with_the_newest_bulletin_on_page_two_records_its_month(env):
    result = importing(env, http=two_page_serving(APR), events=(at(0, 1), at(0, 2), at(0, 3)))
    assert result["in_range"] == 6
    assert fetch_latest_source_check(*PAIR, engine=env.app) == SourceCheck(SourceCheckState.SUCCESS, at(0, 1), JAN_2026)


def test_an_unrelated_market_report_and_a_current_month_bulletin_keep_the_source_healthy(env):
    importing(env, http=serving([*COLLECTION, REPORT, CURRENT_MONTH]), events=(at(0, 1), at(0, 2), at(0, 3)))
    assert fetch_latest_source_check(*PAIR, engine=env.app) == SourceCheck(
        SourceCheckState.SUCCESS, at(0, 1), Observation(ObservationId.month(2026, 11)))


def test_a_redirect_records_an_http_error_and_is_never_followed(env):
    seen = []
    with pytest.raises(httpx.HTTPStatusError):
        importing(env, http=serving(seen=seen, follow_redirects=True, download=redirect_to("https://evil.example/x.pdf")),
                  events=(at(0, 1),))
    assert not [u for u in seen if "evil" in u]
    checks, attempts, results = ledger(env)
    assert summary(checks) == [(*PAIR, at(0, 1), "error", None, None, None, None, "source.http_error")]
    assert attempts == [] and results == [] and agriculture_rows(env) == []


def test_a_future_month_under_a_positive_offset_now_records_an_invalid_response(env):
    importing(env, events=(at(0, 1), at(0, 2), at(0, 3)))
    before = agriculture_rows(env)
    plus_two = datetime(2026, 12, 1, 0, 30, tzinfo=timezone(timedelta(hours=2)))  # 2026-11-30T22:30Z: November in UTC
    with pytest.raises(AgricultureSourceError, match="future observation period"):
        importing(env, http=serving([*COLLECTION, FUTURE_MONTH]), events=(at(5, 1),), now=plus_two)
    assert fetch_latest_source_check(*PAIR, engine=env.app) == SourceCheck(SourceCheckState.ERROR, at(5, 1))
    assert agriculture_rows(env) == before
