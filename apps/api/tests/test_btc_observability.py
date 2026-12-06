"""Offline tests for the second observability producer: the manual Bitstamp BTC/USD completed-daily-candle importer (backfill_btc),
plus the adapter hardening it relies on (source-controlled decode/conversion failures surface as BitstampError). SYNTHETIC
Bitstamp responses through httpx.MockTransport; the ledger and the BTC store are replaced by a recorder, so no database or network
is used. The real-PostgreSQL proof is in test_btc_observability_db.py."""

import asyncio
import threading
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

from app.jobs import backfill_btc as job
from app.services import bitstamp_btc, data_observability
from app.services.bitstamp_btc import BitstampError, fetch_daily_candles, get_bitstamp_btc_quote, parse_candle, parse_ticker
from app.services.btc_store import BtcConflictError
from app.services.data_freshness import Observation, ObservationId, SourceCheck, SourceCheckState
from app.services.data_observability import IngestionOutcome
from test_btc import at_day, candle_row, client_for, envelope, paged_handler, ticker

UTC = timezone.utc
NOW = at_day(5)  # 2026-01-06 06:00 UTC: the newest completed UTC day is 2026-01-05 (day 4)
ROWS = [candle_row(n) for n in range(5)]  # 2026-01-01 .. 2026-01-05
JAN5 = Observation(ObservationId.day(date(2026, 1, 5)))
T1, T2, T3 = (datetime(2026, 1, 6, 6, 0, s, tzinfo=UTC) for s in (1, 2, 3))
PAIR = ("btc.usd.daily", "bitstamp.ohlc")
DB_CALLS = ("record_source_check", "start_ingestion_attempt", "finish_ingestion_attempt", "save_daily_candles")


def run(coro):
    return asyncio.run(coro)


class Clock:
    def __init__(self, *instants):
        self.instants = list(instants)

    def __call__(self):
        assert self.instants, "the event clock was read more often than expected"
        return self.instants.pop(0)


class Ledger:
    """Stands in for the ledger and the BTC store; records every call in order. `fail` maps an event name to an exception."""

    def __init__(self, monkeypatch, *, save_result=(5, 0), fail=None):
        self.events, self.fail, self.save_result = [], dict(fail or {}), save_result
        monkeypatch.setattr(job, "record_source_check", self.record_source_check)
        monkeypatch.setattr(job, "start_ingestion_attempt", self.start_ingestion_attempt)
        monkeypatch.setattr(job, "finish_ingestion_attempt", self.finish_ingestion_attempt)
        monkeypatch.setattr(job, "save_daily_candles", self.save_daily_candles)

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

    def save_daily_candles(self, candles, *, retrieved_at, engine=None):
        self.events.append(("save", [c.candle_open_at.date() for c in candles], retrieved_at))
        self._maybe_fail("save")
        return self.save_result

    def finish_ingestion_attempt(self, attempt_id, *, finished_at, outcome, error_code=None, engine=None):
        data_observability.ingestion_result_row(attempt_id, finished_at, outcome, error_code)
        self.events.append(("finish", attempt_id, finished_at, outcome, error_code))
        self._maybe_fail("finish")
        return True

    def names(self):
        return [e[0] for e in self.events]


def forbid_database(monkeypatch):
    for name in DB_CALLS:
        monkeypatch.setattr(job, name, lambda *a, _n=name, **k: pytest.fail(f"dry run must not call {_n}"))
    monkeypatch.setattr(data_observability, "get_engine", lambda: pytest.fail("dry run must not reach PostgreSQL"))
    import app.services.btc_store as store
    monkeypatch.setattr(store, "get_engine", lambda: pytest.fail("dry run must not reach PostgreSQL"))


def source(pages=(ROWS,), seen=None):
    return client_for(paged_handler(list(pages), [] if seen is None else seen))


def importing(start=date(2026, 1, 1), end=None, *, client=None, clock=None, dry_run=False, now=NOW):
    return run(job.run_import(start, end, dry_run=dry_run, client=client or source(), now=now, delay=0, clock=clock))


def check(state, at, observation=None, code=None):
    return ("check", *PAIR, SourceCheck(state, at, observation), code)


def json_client(body: bytes):
    return client_for(lambda r: httpx.Response(200, content=body, headers={"content-type": "application/json"}))


# --------------------------------------------------------------------------------------- adapter hardening (source -> BitstampError)
@pytest.mark.parametrize("body", [b"{not json", b'{"data": "\xff\xfe"}', b"[" * 200000 + b"]" * 200000], ids=["malformed", "utf8", "nesting"])
def test_undecodable_json_is_a_bitstamp_error_for_candles_and_ticker(body):
    with pytest.raises(BitstampError, match="^Invalid JSON response$") as raised:
        run(fetch_daily_candles(date(2026, 1, 1), client=json_client(body), now=NOW, delay=0))
    assert type(raised.value) is BitstampError
    with pytest.raises(BitstampError, match="^Invalid JSON response$"):
        run(get_bitstamp_btc_quote(client=json_client(body)))


@pytest.mark.parametrize("value", ["999999999999", "253402300800"])  # grammar-valid, beyond datetime's year 9999
def test_out_of_range_timestamps_are_bitstamp_errors_not_value_errors(value):
    with pytest.raises(BitstampError, match="Out-of-range timestamp") as raised:
        parse_candle({**candle_row(0), "timestamp": value})
    assert type(raised.value) is BitstampError and value not in str(raised.value)
    with pytest.raises(BitstampError, match="Out-of-range timestamp"):
        parse_ticker(ticker(timestamp=value), retrieved_at=NOW)


def test_the_largest_in_range_timestamp_still_converts():
    assert bitstamp_btc._unix("253402214400", "t") == datetime(9999, 12, 31, tzinfo=UTC)


# ------------------------------------------------------------------------- pagination reaches the newest completed UTC day
@pytest.mark.parametrize("pages", [[ROWS], [ROWS[:2], ROWS[2:4], ROWS[4:]], [ROWS[:1], ROWS[1:]]])
def test_a_successful_fetch_always_ends_on_the_newest_completed_utc_day(pages):
    candles, count = run(fetch_daily_candles(date(2026, 1, 1), client=source(pages), now=NOW, delay=0))
    assert count == len(pages) and candles[-1].candle_open_at.date() == date(2026, 1, 5)  # the day before now's UTC day


def test_a_fetch_that_stops_short_of_the_newest_completed_day_never_succeeds():
    with pytest.raises(BitstampError):  # pages that end at day 3 are followed by an empty page: refused, not "complete"
        run(fetch_daily_candles(date(2026, 1, 1), client=source([ROWS[:4], []]), now=NOW, delay=0))


# ---------------------------------------------------------------------------------------------------------------- dry run
def test_valid_dry_run_is_database_free(monkeypatch):
    forbid_database(monkeypatch)
    seen = []
    result = importing(client=source(seen=seen), dry_run=True, clock=Clock())
    assert (result["pages"], result["candles"], result["inserted"]) == (1, 5, 0) and len(seen) == 1


@pytest.mark.parametrize("client", [lambda: json_client(b"{not json"), lambda: source([ROWS[:2], []]),
                                    lambda: client_for(lambda r: httpx.Response(503))])
def test_failing_dry_runs_are_database_free(monkeypatch, client):
    forbid_database(monkeypatch)
    with pytest.raises((BitstampError, httpx.HTTPError)):
        importing(client=client(), dry_run=True, clock=Clock())


# ------------------------------------------------------------------------------------------------- ordering, latest and times
def test_success_order_source_latest_ignores_to_and_exact_event_times(monkeypatch):
    ledger = Ledger(monkeypatch, save_result=(2, 0))
    result = importing(date(2026, 1, 1), date(2026, 1, 2), clock=Clock(T1, T2, T3))
    assert result == {"pages": 1, "candles": 2, "zero_volume": 0, "first": "2026-01-01", "last": "2026-01-02", "inserted": 2,
                      "already_present": 0}
    assert ledger.events == [
        check(SourceCheckState.SUCCESS, T1, JAN5),
        ("attempt", *PAIR, T2, 101),
        ("save", [date(2026, 1, 1), date(2026, 1, 2)], NOW),  # only the selected candles; retrieved_at stays `now`
        ("finish", 202, T3, IngestionOutcome.SUCCESS, None),
    ]
    latest = ledger.events[0][3].latest_observation
    assert latest.identity == ObservationId.day(date(2026, 1, 5)) and latest.identity.kind.value == "date"
    assert latest.published_at is None and latest.identity != ObservationId.day(date(2026, 1, 2))


def test_success_is_recorded_only_after_every_page_validated(monkeypatch):
    ledger = Ledger(monkeypatch)
    seen = []

    def handler(request):
        seen.append(request)
        assert ledger.events == [], "no evidence may be written while pages are still being fetched"
        return httpx.Response(200, json=envelope([ROWS[:2], ROWS[2:4], ROWS[4:]][len(seen) - 1]))
    importing(client=client_for(handler), clock=Clock(T1, T2, T3))
    assert len(seen) == 3 and ledger.names() == ["check", "attempt", "save", "finish"]
    assert ledger.events[0][3].latest_observation == JAN5


def test_a_failure_on_page_three_is_one_error_check_and_no_success(monkeypatch):
    ledger = Ledger(monkeypatch)
    bad = envelope([{**candle_row(4), "timestamp": "999999999999"}])

    def handler(request, pages=iter([envelope(ROWS[:2]), envelope(ROWS[2:4]), bad])):
        return httpx.Response(200, json=next(pages))
    with pytest.raises(BitstampError):
        importing(client=client_for(handler), clock=Clock(T1))
    assert ledger.events == [check(SourceCheckState.ERROR, T1, code="source.invalid_response")]


def test_without_a_clock_a_fixed_now_is_used_and_without_now_the_system_clock_is_aware(monkeypatch):
    ledger = Ledger(monkeypatch)
    importing()
    assert [ledger.events[0][3].checked_at, ledger.events[1][3], ledger.events[3][2]] == [NOW, NOW, NOW]
    ledger = Ledger(monkeypatch)
    real_now = datetime.now(UTC)
    midnight = real_now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = (midnight - timedelta(days=3)).date()  # pagination is defined by the real now when `now` is omitted

    def handler(request):  # serve every completed day up to yesterday (real clock)
        first = int(request.url.params["start"])
        last = int(midnight.timestamp()) - 86400
        return httpx.Response(200, json=envelope([{**candle_row(0), "timestamp": str(t)} for t in range(first, last + 1, 86400)]))
    before = datetime.now(UTC)
    run(job.run_import(start, None, client=client_for(handler), delay=0))
    after = datetime.now(UTC)
    times = [ledger.events[0][3].checked_at, ledger.events[1][3], ledger.events[3][2]]
    assert all(t.tzinfo is not None and before <= t <= after for t in times) and times == sorted(times)


# -------------------------------------------------------------------------------------------------------------- source errors
def test_http_failure_records_source_http_error_and_propagates(monkeypatch):
    ledger = Ledger(monkeypatch)
    with pytest.raises(httpx.HTTPStatusError):
        importing(client=client_for(lambda r: httpx.Response(503, text="upstream secret")), clock=Clock(T1))
    assert ledger.events == [check(SourceCheckState.ERROR, T1, code="source.http_error")]
    ledger = Ledger(monkeypatch)

    def refuse(request):
        raise httpx.ConnectError("refused https://user:pw@example.test")
    with pytest.raises(httpx.ConnectError):
        importing(client=client_for(refuse), clock=Clock(T1))
    assert ledger.events == [check(SourceCheckState.ERROR, T1, code="source.http_error")] and "example.test" not in repr(ledger.events)


def test_an_http_failure_on_a_later_page_is_still_one_http_error_check(monkeypatch):
    ledger = Ledger(monkeypatch)

    def handler(request, n=iter(range(10))):
        return httpx.Response(200, json=envelope(ROWS[:2])) if next(n) == 0 else httpx.Response(502)
    with pytest.raises(httpx.HTTPStatusError):
        importing(client=client_for(handler), clock=Clock(T1))
    assert ledger.events == [check(SourceCheckState.ERROR, T1, code="source.http_error")]


INVALID_SOURCES = {
    "pair": lambda: client_for(lambda r: httpx.Response(200, json=envelope(ROWS, pair="ETH/USD"))),
    "envelope": lambda: client_for(lambda r: httpx.Response(200, json={"data": []})),
    "candle": lambda: client_for(lambda r: httpx.Response(200, json=envelope([{**ROWS[0], "high": "1.00"}]))),
    "overlap": lambda: source([ROWS[:3], ROWS[2:]]),
    "incomplete": lambda: source([ROWS[:3], []]),
    "malformed_json": lambda: json_client(b"{not json"),
    "timestamp_overflow": lambda: client_for(lambda r: httpx.Response(200, json=envelope([{**ROWS[0], "timestamp": "999999999999"}]))),
    "not_json_content_type": lambda: client_for(lambda r: httpx.Response(200, text="<html>", headers={"content-type": "text/html"})),
}


@pytest.mark.parametrize("name", INVALID_SOURCES)
def test_invalid_sources_record_source_invalid_response_without_attempt_or_store(monkeypatch, name):
    ledger = Ledger(monkeypatch)
    with pytest.raises(BitstampError):
        importing(client=INVALID_SOURCES[name](), clock=Clock(T1))
    assert ledger.events == [check(SourceCheckState.ERROR, T1, code="source.invalid_response")]


# ---------------------------------------------------------------------------------------------------------------- range edges
def test_reversed_range_fails_before_any_request_or_evidence(monkeypatch):
    ledger = Ledger(monkeypatch)
    seen = []
    with pytest.raises(job.BackfillError):
        importing(date(2026, 1, 5), date(2026, 1, 1), client=source(seen=seen), clock=Clock())
    assert seen == [] and ledger.events == []


def test_a_start_after_the_newest_completed_day_makes_no_request_and_records_nothing(monkeypatch):
    ledger = Ledger(monkeypatch)
    seen = []
    result = importing(date(2026, 1, 6), None, client=source(seen=seen), clock=Clock())
    assert result == {"pages": 0, "candles": 0, "zero_volume": 0, "first": None, "last": None, "inserted": 0, "already_present": 0}
    assert seen == [] and ledger.events == []  # no request means no source check: neither SUCCESS nor NO_PUBLICATION is invented


def test_a_successful_fetch_with_nothing_selected_records_only_the_check(monkeypatch):
    ledger = Ledger(monkeypatch)
    gappy = [candle_row(0), candle_row(3), candle_row(4)]  # Bitstamp returned no candle for days 1-2 (never fabricated)
    result = importing(date(2026, 1, 2), date(2026, 1, 3), client=source([gappy[1:]]), clock=Clock(T1))
    assert (result["pages"], result["candles"]) == (1, 0)
    assert ledger.events == [check(SourceCheckState.SUCCESS, T1, JAN5)]


# ------------------------------------------------------------------------------------------------------------ ingestion outcomes
def test_a_successful_no_op_is_a_successful_ingestion(monkeypatch):
    ledger = Ledger(monkeypatch, save_result=(0, 5))
    result = importing(clock=Clock(T1, T2, T3))
    assert (result["inserted"], result["already_present"]) == (0, 5)
    assert ledger.events[-1] == ("finish", 202, T3, IngestionOutcome.SUCCESS, None)


def test_a_btc_conflict_finishes_as_store_conflict_and_propagates(monkeypatch):
    conflict = BtcConflictError(1, ["2026-01-02"])
    ledger = Ledger(monkeypatch, fail={"save": conflict})
    with pytest.raises(BtcConflictError) as raised:
        importing(clock=Clock(T1, T2, T3))
    assert raised.value is conflict
    assert ledger.names() == ["check", "attempt", "save", "finish"]
    assert ledger.events[-1] == ("finish", 202, T3, IngestionOutcome.ERROR, "store.conflict")


def test_any_other_store_failure_finishes_as_store_error_and_propagates(monkeypatch):
    failure = RuntimeError("postgresql://user:secret@db/zm")
    ledger = Ledger(monkeypatch, fail={"save": failure})
    with pytest.raises(RuntimeError) as raised:
        importing(clock=Clock(T1, T2, T3))
    assert raised.value is failure
    assert ledger.events[-1] == ("finish", 202, T3, IngestionOutcome.ERROR, "store.error") and "secret" not in repr(ledger.events)


# -------------------------------------------------------------------------------------------------------------- ledger failures
def test_a_failed_success_check_record_stops_before_attempt_and_store(monkeypatch):
    ledger = Ledger(monkeypatch, fail={"check": RuntimeError("ledger down")})
    with pytest.raises(RuntimeError, match="ledger down"):
        importing(clock=Clock(T1))
    assert ledger.names() == ["check"]


def test_a_failed_attempt_start_stops_before_the_store(monkeypatch):
    ledger = Ledger(monkeypatch, fail={"attempt": RuntimeError("ledger down")})
    with pytest.raises(RuntimeError, match="ledger down"):
        importing(clock=Clock(T1, T2))
    assert ledger.names() == ["check", "attempt"]


def test_a_failed_terminal_success_fails_the_job_although_btc_was_saved(monkeypatch):
    ledger = Ledger(monkeypatch, fail={"finish": RuntimeError("ledger down")})
    with pytest.raises(RuntimeError, match="ledger down"):
        importing(clock=Clock(T1, T2, T3))
    assert ledger.names() == ["check", "attempt", "save", "finish"] and ledger.events[-1][3] is IngestionOutcome.SUCCESS


def test_a_failed_terminal_error_propagates_chained_to_the_store_failure(monkeypatch):
    failure = RuntimeError("store down")
    ledger = Ledger(monkeypatch, fail={"save": failure, "finish": RuntimeError("ledger down")})
    with pytest.raises(RuntimeError, match="ledger down") as raised:
        importing(clock=Clock(T1, T2, T3))
    assert raised.value.__context__ is failure and ledger.names() == ["check", "attempt", "save", "finish"]


def test_a_failed_source_error_record_propagates_chained_to_the_source_failure(monkeypatch):
    Ledger(monkeypatch, fail={"check": RuntimeError("ledger down")})
    with pytest.raises(RuntimeError, match="ledger down") as raised:
        importing(client=json_client(b"{not json"), clock=Clock(T1))
    assert isinstance(raised.value.__context__, BitstampError)


# --------------------------------------------------------------------------------------------------------------- CLI and threads
def test_cli_output_is_unchanged_and_never_prints_ledger_ids(monkeypatch, capsys):
    Ledger(monkeypatch)
    real = job.run_import
    monkeypatch.setattr(job, "run_import", lambda s, e, dry_run=False: real(s, e, dry_run=dry_run, client=source(), now=NOW, delay=0))
    assert job.main(["--from", "2026-01-01"]) == 0
    out = capsys.readouterr().out
    assert out == "pages=1 candles=5 zero_volume=0 first=2026-01-01 last=2026-01-05 inserted=5 already_present=0\n"  # exact: no ids


def test_cli_source_error_stays_safe(monkeypatch, capsys):
    ledger = Ledger(monkeypatch)
    real = job.run_import
    monkeypatch.setattr(job, "run_import", lambda s, e, dry_run=False: real(s, e, dry_run=dry_run, client=json_client(b'{"x": "65000.12'),
                                                                               now=NOW, delay=0))
    assert job.main(["--from", "2026-01-01"]) == 1
    assert capsys.readouterr().err == "import failed: Invalid JSON response\n"
    assert [e[4] for e in ledger.events] == ["source.invalid_response"]


def test_ledger_and_store_calls_run_off_the_event_loop(monkeypatch):
    loop_thread = []
    ledger = Ledger(monkeypatch)
    for name in DB_CALLS:
        inner = getattr(job, name)

        def wrapped(*a, _inner=inner, **k):
            assert threading.current_thread() is not loop_thread[0], "synchronous database work ran on the event loop"
            return _inner(*a, **k)
        monkeypatch.setattr(job, name, wrapped)

    async def go():
        loop_thread.append(threading.current_thread())
        return await job.run_import(date(2026, 1, 1), None, client=source(), now=NOW, delay=0, clock=Clock(T1, T2, T3))
    run(go())
    assert ledger.names() == ["check", "attempt", "save", "finish"]


def test_producer_keys_and_error_codes_are_valid_stable_constants():
    assert (job.OBSERVABILITY_DATASET_KEY, job.OBSERVABILITY_SOURCE_KEY) == PAIR
    assert all(data_observability.validate_key(k) == k for k in PAIR)
    codes = (job.SOURCE_HTTP_ERROR, job.SOURCE_INVALID_RESPONSE, job.STORE_CONFLICT, job.STORE_ERROR)
    assert codes == ("source.http_error", "source.invalid_response", "store.conflict", "store.error")
    assert all(data_observability.validate_error_code(c) == c for c in codes)


def test_the_job_does_not_evaluate_freshness_and_the_live_ticker_records_nothing():
    import inspect
    source_text = inspect.getsource(job)
    assert "evaluate_freshness" not in source_text and "FreshnessPolicy" not in source_text
    adapter = inspect.getsource(bitstamp_btc)
    assert "data_observability" not in adapter and "record_source_check" not in adapter
