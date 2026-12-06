"""Offline tests for the first observability producer: the manual IMF Copper importer (backfill_copper). SYNTHETIC IMF responses
through httpx.MockTransport; the ledger and the Copper store are replaced by a recorder, so no database or network is used.
The real-PostgreSQL proof is in test_copper_observability_db.py."""

import asyncio
from datetime import date, datetime, timezone

import httpx
import pytest

from app.jobs import backfill_copper as job
from app.services import data_observability
from app.services.copper_store import CopperConflictError
from app.services.data_freshness import Observation, ObservationId, SourceCheck, SourceCheckState
from app.services.data_observability import IngestionOutcome
from app.services.imf_pcps import ImfCopperError
from test_copper import NOW, SERIES, client_for, make_payload, serve

UTC = timezone.utc
T1, T2, T3 = (datetime(2026, 11, 14, 12, 0, s, tzinfo=UTC) for s in (1, 2, 3))
MAY = Observation(ObservationId.month(2026, 5))  # the newest month of SERIES (March is not published)


def run(coro):
    return asyncio.run(coro)


class Clock:
    """Deterministic event clock: returns the given instants in order and fails if read more often than expected."""

    def __init__(self, *instants):
        self.instants = list(instants)

    def __call__(self):
        assert self.instants, "the event clock was read more often than expected"
        return self.instants.pop(0)


class Ledger:
    """Stands in for the ledger and the Copper store; records every call in order. `fail` maps an event name to an exception."""

    def __init__(self, monkeypatch, *, save_result=(4, 0), fail=None):
        self.events, self.fail, self.save_result = [], dict(fail or {}), save_result
        monkeypatch.setattr(job, "record_source_check", self.record_source_check)
        monkeypatch.setattr(job, "start_ingestion_attempt", self.start_ingestion_attempt)
        monkeypatch.setattr(job, "finish_ingestion_attempt", self.finish_ingestion_attempt)
        monkeypatch.setattr(job, "save_copper_months", self.save_copper_months)

    def _maybe_fail(self, name):
        if name in self.fail:
            raise self.fail[name]

    def record_source_check(self, dataset_key, source_key, check, *, error_code=None, engine=None):
        data_observability.source_check_row(dataset_key, source_key, check, error_code)  # the real validation
        self.events.append(("check", dataset_key, source_key, check, error_code))
        self._maybe_fail("check")
        return 101

    def start_ingestion_attempt(self, dataset_key, source_key, *, started_at, source_check_id=None, engine=None):
        self.events.append(("attempt", dataset_key, source_key, started_at, source_check_id))
        self._maybe_fail("attempt")
        return 202

    def save_copper_months(self, months, *, source_url, retrieved_at, engine=None):
        self.events.append(("save", [m.period_start for m in months], retrieved_at))
        self._maybe_fail("save")
        return self.save_result

    def finish_ingestion_attempt(self, attempt_id, *, finished_at, outcome, error_code=None, engine=None):
        data_observability.ingestion_result_row(attempt_id, finished_at, outcome, error_code)
        self.events.append(("finish", attempt_id, finished_at, outcome, error_code))
        self._maybe_fail("finish")
        return True

    def names(self):
        return [e[0] for e in self.events]


def counting(series=SERIES):
    handler, seen = serve(series)
    return client_for(handler), seen


# ------------------------------------------------------------------------------------------------------------ 1 dry run
def test_dry_run_is_database_free_and_records_nothing(monkeypatch):
    for name in ("record_source_check", "start_ingestion_attempt", "finish_ingestion_attempt", "save_copper_months"):
        monkeypatch.setattr(job, name, lambda *a, _n=name, **k: pytest.fail(f"dry run must not call {_n}"))
    client, seen = counting()
    result = run(job.run_import(date(2026, 1, 1), None, dry_run=True, client=client, now=NOW, clock=Clock()))
    assert result == {"months_requested": 5, "selected": 4, "not_published": 1, "inserted": 0, "already_present": 0}
    assert len(seen) == 1


def test_dry_run_source_failures_record_nothing(monkeypatch):
    for name in ("record_source_check", "start_ingestion_attempt", "finish_ingestion_attempt", "save_copper_months"):
        monkeypatch.setattr(job, name, lambda *a, _n=name, **k: pytest.fail(f"dry run must not call {_n}"))
    with pytest.raises(httpx.HTTPStatusError):
        run(job.run_import(date(2026, 1, 1), None, dry_run=True, client=client_for(lambda r: httpx.Response(503)), now=NOW))
    bad = client_for(lambda r: httpx.Response(200, json={"data": []}, headers={"content-type": "application/json"}))
    with pytest.raises(ImfCopperError):
        run(job.run_import(date(2026, 1, 1), None, dry_run=True, client=bad, now=NOW))


# ------------------------------------------------------------------------------------------------- 2, 14 ordering and timestamps
def test_successful_import_order_latest_source_month_and_exact_event_times(monkeypatch):
    ledger = Ledger(monkeypatch, save_result=(2, 0))
    client, seen = counting()
    result = run(job.run_import(date(2026, 1, 1), date(2026, 2, 1), client=client, engine="ENGINE", now=NOW, clock=Clock(T1, T2, T3)))
    assert result == {"months_requested": 2, "selected": 2, "not_published": 0, "inserted": 2, "already_present": 0}
    assert len(seen) == 1
    assert ledger.events == [
        ("check", "copper.monthly", "imf.pcps", SourceCheck(SourceCheckState.SUCCESS, T1, MAY), None),
        ("attempt", "copper.monthly", "imf.pcps", T2, 101),
        ("save", [date(2026, 1, 1), date(2026, 2, 1)], NOW),  # Copper retrieval provenance keeps using `now`
        ("finish", 202, T3, IngestionOutcome.SUCCESS, None),
    ]
    latest = ledger.events[0][3].latest_observation
    # the source's newest month, not the requested start/end nor the newest SELECTED month (February)
    assert latest.identity == ObservationId.month(2026, 5) and latest.published_at is None
    assert latest.identity not in (ObservationId.month(2026, 1), ObservationId.month(2026, 2))
    assert T1 <= T2 <= T3


def test_source_fetch_and_parse_complete_before_the_check_is_recorded(monkeypatch):
    ledger = Ledger(monkeypatch)
    order = []
    real_parse = job.parse_copper_series

    def parse(payload):
        order.append("parse")
        assert ledger.events == []
        return real_parse(payload)
    monkeypatch.setattr(job, "parse_copper_series", parse)
    run(job.run_import(date(2026, 1, 1), None, client=counting()[0], now=NOW, clock=Clock(T1, T2, T3)))
    assert order == ["parse"] and ledger.names() == ["check", "attempt", "save", "finish"]


def test_without_a_clock_a_fixed_now_is_used_and_without_now_the_system_clock_is_aware(monkeypatch):
    ledger = Ledger(monkeypatch)
    run(job.run_import(date(2026, 1, 1), None, client=counting()[0], now=NOW))
    assert ledger.events[0][3].checked_at == NOW and ledger.events[1][3] == NOW and ledger.events[3][2] == NOW
    ledger = Ledger(monkeypatch)
    before = datetime.now(UTC)
    run(job.run_import(date(2026, 1, 1), None, client=counting()[0]))
    after = datetime.now(UTC)
    times = [ledger.events[0][3].checked_at, ledger.events[1][3], ledger.events[3][2]]
    assert all(t.tzinfo is not None and before <= t <= after for t in times) and times == sorted(times)
    assert ledger.events[2][2].tzinfo is not None  # Copper retrieved_at still defaults to an aware now


# ------------------------------------------------------------------------------------------------------------ 3, 4 source errors
def test_http_failure_records_a_source_http_error_and_propagates(monkeypatch):
    ledger = Ledger(monkeypatch)
    with pytest.raises(httpx.HTTPStatusError):
        run(job.run_import(date(2026, 1, 1), None, client=client_for(lambda r: httpx.Response(503, text="secret body")), now=NOW,
                           clock=Clock(T1)))
    assert ledger.events == [("check", "copper.monthly", "imf.pcps", SourceCheck(SourceCheckState.ERROR, T1), "source.http_error")]
    ledger = Ledger(monkeypatch)

    def refuse(request):
        raise httpx.ConnectError("connection refused to https://user:pw@example.test")
    with pytest.raises(httpx.ConnectError):
        run(job.run_import(date(2026, 1, 1), None, client=client_for(refuse), now=NOW, clock=Clock(T1)))
    assert ledger.names() == ["check"] and ledger.events[0][4] == "source.http_error"
    assert "example.test" not in repr(ledger.events)


@pytest.mark.parametrize("response", [
    httpx.Response(200, json={"data": {"dataSets": []}}, headers={"content-type": "application/json"}),
    httpx.Response(200, text="<html>maintenance</html>", headers={"content-type": "text/html"}),
    httpx.Response(200, content=b"{not json", headers={"content-type": "application/json"}),
    httpx.Response(302, headers={"location": "https://api.imf.org/elsewhere"}),
])
def test_invalid_source_response_records_source_invalid_response_and_propagates(monkeypatch, response):
    ledger = Ledger(monkeypatch)
    with pytest.raises(ImfCopperError):
        run(job.run_import(date(2026, 1, 1), None, client=client_for(lambda r: response), now=NOW, clock=Clock(T1)))
    assert ledger.events == [("check", "copper.monthly", "imf.pcps", SourceCheck(SourceCheckState.ERROR, T1), "source.invalid_response")]


def test_one_malformed_observation_is_an_invalid_response_not_a_success(monkeypatch):
    ledger = Ledger(monkeypatch)
    bad = make_payload(dict(SERIES, **{"2026-M05": "NaN"}))
    client = client_for(lambda r: httpx.Response(200, json=bad, headers={"content-type": "application/json"}))
    with pytest.raises(ImfCopperError):
        run(job.run_import(date(2026, 1, 1), None, client=client, now=NOW, clock=Clock(T1)))
    assert [e[3].state for e in ledger.events] == [SourceCheckState.ERROR]


# ---------------------------------------------------------------------------------------------------------- 5, 6, 7 range rules
def test_reversed_range_is_rejected_before_any_request_or_evidence(monkeypatch):
    ledger = Ledger(monkeypatch)
    client, seen = counting()
    with pytest.raises(job.BackfillError):
        run(job.run_import(date(2026, 4, 1), date(2026, 2, 1), client=client, now=NOW, clock=Clock()))
    assert seen == [] and ledger.events == []


@pytest.mark.parametrize("start,end", [(date(2025, 12, 1), None), (date(2026, 1, 1), date(2026, 6, 1)), (date(2026, 6, 1), None)])
def test_range_errors_after_a_successful_check_keep_the_success_and_start_no_attempt(monkeypatch, start, end):
    ledger = Ledger(monkeypatch)
    with pytest.raises(job.BackfillError):
        run(job.run_import(start, end, client=counting()[0], now=NOW, clock=Clock(T1)))
    assert ledger.events == [("check", "copper.monthly", "imf.pcps", SourceCheck(SourceCheckState.SUCCESS, T1, MAY), None)]


def test_a_valid_range_with_nothing_published_records_the_check_but_no_attempt(monkeypatch):
    ledger = Ledger(monkeypatch)
    result = run(job.run_import(date(2026, 3, 1), date(2026, 3, 1), client=counting()[0], now=NOW, clock=Clock(T1)))
    assert result == {"months_requested": 1, "selected": 0, "not_published": 1, "inserted": 0, "already_present": 0}
    assert ledger.events == [("check", "copper.monthly", "imf.pcps", SourceCheck(SourceCheckState.SUCCESS, T1, MAY), None)]


# ------------------------------------------------------------------------------------------------------ 8, 9, 10 ingestion outcomes
def test_a_successful_no_op_is_a_successful_ingestion(monkeypatch):
    ledger = Ledger(monkeypatch, save_result=(0, 4))
    result = run(job.run_import(date(2026, 1, 1), None, client=counting()[0], now=NOW, clock=Clock(T1, T2, T3)))
    assert (result["inserted"], result["already_present"]) == (0, 4)
    assert ledger.events[-1] == ("finish", 202, T3, IngestionOutcome.SUCCESS, None)


def test_a_copper_conflict_finishes_the_attempt_as_store_conflict_and_propagates(monkeypatch):
    conflict = CopperConflictError(1, ["COPPER 2026-02"])
    ledger = Ledger(monkeypatch, fail={"save": conflict})
    with pytest.raises(CopperConflictError) as raised:
        run(job.run_import(date(2026, 1, 1), None, client=counting()[0], now=NOW, clock=Clock(T1, T2, T3)))
    assert raised.value is conflict
    assert ledger.names() == ["check", "attempt", "save", "finish"]
    assert ledger.events[0][3].state is SourceCheckState.SUCCESS
    assert ledger.events[-1] == ("finish", 202, T3, IngestionOutcome.ERROR, "store.conflict")


def test_any_other_store_failure_finishes_as_store_error_and_propagates(monkeypatch):
    failure = RuntimeError("could not connect to postgresql://user:secret@db/zm")
    ledger = Ledger(monkeypatch, fail={"save": failure})
    with pytest.raises(RuntimeError) as raised:
        run(job.run_import(date(2026, 1, 1), None, client=counting()[0], now=NOW, clock=Clock(T1, T2, T3)))
    assert raised.value is failure
    assert ledger.events[-1] == ("finish", 202, T3, IngestionOutcome.ERROR, "store.error")
    assert "secret" not in repr(ledger.events)


# -------------------------------------------------------------------------------------------------- 11, 12, 13 ledger failures
def test_a_failed_success_check_record_stops_before_any_attempt_or_store(monkeypatch):
    ledger = Ledger(monkeypatch, fail={"check": RuntimeError("ledger down")})
    with pytest.raises(RuntimeError, match="ledger down"):
        run(job.run_import(date(2026, 1, 1), None, client=counting()[0], now=NOW, clock=Clock(T1)))
    assert ledger.names() == ["check"]


def test_a_failed_attempt_start_stops_before_the_store(monkeypatch):
    ledger = Ledger(monkeypatch, fail={"attempt": RuntimeError("ledger down")})
    with pytest.raises(RuntimeError, match="ledger down"):
        run(job.run_import(date(2026, 1, 1), None, client=counting()[0], now=NOW, clock=Clock(T1, T2)))
    assert ledger.names() == ["check", "attempt"]


def test_a_failed_terminal_success_record_fails_the_job_although_copper_was_saved(monkeypatch):
    """The Copper transaction committed (save returned) but the attempt has no terminal row: the job must not report success."""
    ledger = Ledger(monkeypatch, fail={"finish": RuntimeError("ledger down")})
    with pytest.raises(RuntimeError, match="ledger down"):
        run(job.run_import(date(2026, 1, 1), None, client=counting()[0], now=NOW, clock=Clock(T1, T2, T3)))
    assert ledger.names() == ["check", "attempt", "save", "finish"]
    assert ledger.events[-1][3] is IngestionOutcome.SUCCESS


def test_a_failed_terminal_error_record_propagates_chained_to_the_store_failure(monkeypatch):
    conflict = CopperConflictError(1, ["COPPER 2026-02"])
    ledger = Ledger(monkeypatch, fail={"save": conflict, "finish": RuntimeError("ledger down")})
    with pytest.raises(RuntimeError, match="ledger down") as raised:
        run(job.run_import(date(2026, 1, 1), None, client=counting()[0], now=NOW, clock=Clock(T1, T2, T3)))
    assert raised.value.__context__ is conflict
    assert ledger.names() == ["check", "attempt", "save", "finish"]


def test_a_failed_source_error_record_propagates_chained_to_the_source_failure(monkeypatch):
    Ledger(monkeypatch, fail={"check": RuntimeError("ledger down")})
    with pytest.raises(RuntimeError, match="ledger down") as raised:
        run(job.run_import(date(2026, 1, 1), None, client=client_for(lambda r: httpx.Response(503)), now=NOW, clock=Clock(T1)))
    assert isinstance(raised.value.__context__, httpx.HTTPStatusError)


# --------------------------------------------------------------------------------------------------------------- CLI and threads
def test_cli_output_is_unchanged_and_never_prints_ledger_ids(monkeypatch, capsys):
    Ledger(monkeypatch)
    monkeypatch.setattr(job, "new_client", lambda: counting()[0])
    assert job.main(["--from", "2026-01"]) == 0
    out = capsys.readouterr().out
    assert out == "months_requested=5 selected=4 not_published=1 inserted=4 already_present=0\n"
    assert "101" not in out and "202" not in out


def test_ledger_and_store_calls_run_off_the_event_loop(monkeypatch):
    import threading
    loop_thread = []
    ledger = Ledger(monkeypatch)
    for name in ("record_source_check", "start_ingestion_attempt", "save_copper_months", "finish_ingestion_attempt"):
        inner = getattr(job, name)

        def wrapped(*a, _inner=inner, **k):
            assert threading.current_thread() is not loop_thread[0], "synchronous database work ran on the event loop"
            return _inner(*a, **k)
        monkeypatch.setattr(job, name, wrapped)

    async def go():
        loop_thread.append(threading.current_thread())
        return await job.run_import(date(2026, 1, 1), None, client=counting()[0], now=NOW, clock=Clock(T1, T2, T3))
    run(go())
    assert ledger.names() == ["check", "attempt", "save", "finish"]


def test_producer_keys_and_error_codes_are_valid_stable_constants():
    assert (job.OBSERVABILITY_DATASET_KEY, job.OBSERVABILITY_SOURCE_KEY) == ("copper.monthly", "imf.pcps")
    for key in (job.OBSERVABILITY_DATASET_KEY, job.OBSERVABILITY_SOURCE_KEY):
        assert data_observability.validate_key(key) == key
    codes = (job.SOURCE_HTTP_ERROR, job.SOURCE_INVALID_RESPONSE, job.STORE_CONFLICT, job.STORE_ERROR)
    assert codes == ("source.http_error", "source.invalid_response", "store.conflict", "store.error")
    assert all(data_observability.validate_error_code(c) == c for c in codes)


def test_the_job_does_not_evaluate_freshness():
    import inspect
    source = inspect.getsource(job)
    assert "evaluate_freshness" not in source and "FreshnessPolicy" not in source


# ---------------------------------------------------------------------------- malformed calendar content (year 0000) is a source error
YEAR_ZERO = make_payload({"0000-M01": "98765.4321", "2026-M01": "12000.5"})


def year_zero_client():
    return client_for(lambda r: httpx.Response(200, json=YEAR_ZERO, headers={"content-type": "application/json"}))


def test_year_zero_source_records_exactly_one_invalid_response_check_and_nothing_else(monkeypatch):
    ledger = Ledger(monkeypatch)
    with pytest.raises(ImfCopperError):
        run(job.run_import(date(2026, 1, 1), None, client=year_zero_client(), now=NOW, clock=Clock(T1)))
    assert ledger.events == [("check", "copper.monthly", "imf.pcps", SourceCheck(SourceCheckState.ERROR, T1), "source.invalid_response")]
    assert ledger.events[0][3].latest_observation is None


def test_year_zero_dry_run_propagates_and_touches_nothing(monkeypatch):
    for name in ("record_source_check", "start_ingestion_attempt", "finish_ingestion_attempt", "save_copper_months"):
        monkeypatch.setattr(job, name, lambda *a, _n=name, **k: pytest.fail(f"dry run must not call {_n}"))
    monkeypatch.setattr(data_observability, "get_engine", lambda: pytest.fail("dry run must not reach PostgreSQL"))
    with pytest.raises(ImfCopperError):
        run(job.run_import(date(2026, 1, 1), None, dry_run=True, client=year_zero_client(), now=NOW, clock=Clock()))


def test_year_zero_through_the_cli_is_a_safe_error(monkeypatch, capsys):
    ledger = Ledger(monkeypatch)
    monkeypatch.setattr(job, "new_client", year_zero_client)
    assert job.main(["--from", "2026-01"]) == 1
    err = capsys.readouterr().err
    assert err == "import failed: Malformed monthly period\n" and "98765" not in err
    assert [e[4] for e in ledger.events] == ["source.invalid_response"]
