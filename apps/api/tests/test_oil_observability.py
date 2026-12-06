"""Offline tests for the third observability producer: the manual World Bank Pink Sheet Brent/WTI monthly importer (backfill_oil),
plus the parser hardening it relies on (source-controlled calendar/number failures and an all-missing workbook surface as
WorldBankOilError). SYNTHETIC discovery HTML and workbooks through httpx.MockTransport; the ledger and the Oil store are replaced by
a recorder, so no database or network is used. The real-PostgreSQL proof is in test_oil_observability_db.py."""

import asyncio
import inspect
import io
import threading
import zipfile
from datetime import date, datetime, timezone

import httpx
import pytest

from app.jobs import backfill_oil as job
from app.services import data_observability, oil_store, worldbank_oil
from app.services.data_freshness import Observation, ObservationId, SourceCheck, SourceCheckState
from app.services.data_observability import IngestionOutcome
from app.services.oil_store import OilConflictError
from app.services.worldbank_oil import WorldBankOilError, parse_workbook
from test_oil import NOW, PAGE_HTML, WORKBOOK_URL, XLSX_TYPE, make_rows, mock_client, serving, workbook

UTC = timezone.utc
PAIR = ("oil.benchmarks.monthly", "worldbank.pink_sheet")
OCT = Observation(ObservationId.month(2026, 10))  # the fixture's newest published month (rows 2025M12..2026M10)
T1, T2, T3 = (datetime(2026, 11, 14, 10, 0, s, tzinfo=UTC) for s in (1, 2, 3))
DB_CALLS = ("record_source_check", "start_ingestion_attempt", "finish_ingestion_attempt", "save_oil_observations")
PAGE_URL = "https://www.worldbank.org/en/research/commodity-markets"


def run(coro):
    return asyncio.run(coro)


def row(key, brent=70.0, wti=65.0):
    return (key, "junk", brent, "junk", wti, "junk")


class Clock:
    def __init__(self, *instants):
        self.instants = list(instants)

    def __call__(self):
        assert self.instants, "the event clock was read more often than expected"
        return self.instants.pop(0)


class Ledger:
    """Stands in for the ledger and the Oil store; records every call in order. `fail` maps an event name to an exception."""

    def __init__(self, monkeypatch, *, save_result=(6, 0), fail=None):
        self.events, self.fail, self.save_result, self.threads = [], dict(fail or {}), save_result, []
        for name in DB_CALLS:
            monkeypatch.setattr(job, name, getattr(self, name))

    def _note(self, event, name):
        self.events.append(event)
        self.threads.append(threading.get_ident())
        if name in self.fail:
            raise self.fail[name]

    def record_source_check(self, dataset_key, source_key, check, *, error_code=None, engine=None):
        data_observability.source_check_row(dataset_key, source_key, check, error_code)  # the real validation
        self._note(("check", dataset_key, source_key, check, error_code), "check")
        return 101

    def start_ingestion_attempt(self, dataset_key, source_key, *, started_at, source_check_id=None, engine=None):
        self._note(("attempt", dataset_key, source_key, started_at, source_check_id), "attempt")
        return 202

    def save_oil_observations(self, points, *, publication_date, source_url, retrieved_at, engine=None):
        self._note(("save", sorted({(p.period_start.year, p.period_start.month) for p in points}), len(points), publication_date,
                    source_url, retrieved_at), "save")
        return self.save_result

    def finish_ingestion_attempt(self, attempt_id, *, finished_at, outcome, error_code=None, engine=None):
        data_observability.ingestion_result_row(attempt_id, finished_at, outcome, error_code)
        self._note(("finish", attempt_id, finished_at, outcome, error_code), "finish")
        return True

    def names(self):
        return [e[0] for e in self.events]


def forbid_database(monkeypatch):
    for name in DB_CALLS:
        monkeypatch.setattr(job, name, lambda *a, _n=name, **k: pytest.fail(f"dry run must not call {_n}"))
    monkeypatch.setattr(data_observability, "get_engine", lambda: pytest.fail("dry run must not reach PostgreSQL"))
    monkeypatch.setattr(oil_store, "get_engine", lambda: pytest.fail("dry run must not reach PostgreSQL"))


def client(book=None, page=PAGE_HTML, seen=None):
    return mock_client(serving(page=page, book=book, seen=seen))


def importing(start=date(2026, 1, 1), end=date(2026, 3, 1), *, http=None, clock=None, dry_run=False, now=NOW):
    return run(job.run_import(start, end, dry_run=dry_run, client=http or client(), now=now, clock=clock))


def check(state, at, observation=None, code=None):
    return ("check", *PAIR, SourceCheck(state, at, observation), code)


MARKER_CELL = b'<c r="C17" t="n"><v>424242</v></c>'  # the Brent 2026M10 cell as openpyxl writes it (a numeric cell)


def cell_xml_workbook(cell: bytes) -> bytes:
    """A real XLSX whose Brent 2026M10 cell element is replaced verbatim in the worksheet XML: the source-controlled bytes openpyxl
    decodes lazily while rows are iterated (it cannot write such cells itself)."""
    source = io.BytesIO(workbook(make_rows(**{"2026M10": (424242, 97.7)})))
    out = io.BytesIO()
    with zipfile.ZipFile(source) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            data = src.read(info.filename)
            if info.filename.startswith("xl/worksheets/"):
                assert data.count(MARKER_CELL) == 1
                data = data.replace(MARKER_CELL, cell)
            dst.writestr(info, data)
    return out.getvalue()


def huge_integer_cell_workbook() -> bytes:
    """A 400-digit integer: openpyxl decodes it to a Python int that is too large for a float."""
    return cell_xml_workbook(b'<c r="C17" t="n"><v>' + b"9" * 400 + b"</v></c>")


# Cells that openpyxl fails to decode lazily, during row iteration (load_workbook itself succeeds). Before the fix each escaped
# parse_workbook as the raw library exception named here.
LAZY = {
    "not-a-number": b'<c r="C17" t="n"><v>not-a-number</v></c>',      # ValueError
    "5001-digits": b'<c r="C17" t="n"><v>' + b"9" * 5001 + b"</v></c>",  # ValueError: int string conversion limit
    "nan-text": b'<c r="C17" t="n"><v>nan</v></c>',                    # ValueError
    "shared-string-index": b'<c r="C17" t="s"><v>999</v></c>',          # IndexError
    "date-garbage": b'<c r="C17" t="d"><v>garbage</v></c>',             # ValueError
    "bad-cell-reference": b'<c r="ZZZZZZZZ17" t="n"><v>1</v></c>',      # ValueError
    "broken-xml": b'<c r="C17" t="n"><v>1</c>',                         # xml.etree.ElementTree.ParseError
}
LAZY_PRODUCER = ("not-a-number", "5001-digits")
MALFORMED_LOCATIONS = ("https://[", "//[")


def redirecting_to(location, host="thedocs.worldbank.org"):
    """`host` answers every request with a redirect to `location`; the other host serves the normal fixture."""
    def handler(request):
        if request.url.host == host:
            return httpx.Response(302, headers={"location": location})
        if request.url.host == "www.worldbank.org":
            return httpx.Response(200, content=PAGE_HTML.encode(), headers={"content-type": "text/html"})
        return httpx.Response(200, content=workbook(), headers={"content-type": XLSX_TYPE})
    return mock_client(handler)


# ------------------------------------------------------------------- parser hardening (source-controlled -> WorldBankOilError)
@pytest.mark.parametrize("rows,updated", [
    ([row("0000M01")], "Updated on January 31, 2000"),
    ([row("9999M12")], "Updated on January 31, 2000"),
    ([row("9999M11"), row("9999M12")], "Updated on December 01, 9999"),
], ids=["year-0000", "year-9999-december", "into-year-10000"])
def test_grammar_valid_months_outside_the_calendar_are_world_bank_errors(rows, updated):
    with pytest.raises(WorldBankOilError, match="^Month outside the supported calendar range$") as raised:
        parse_workbook(workbook(rows, updated=updated))
    assert type(raised.value) is WorldBankOilError


def test_the_calendar_boundary_months_that_exist_still_parse():
    assert parse_workbook(workbook([row("0001M01")], updated="Updated on November 03, 2026")).first_month == date(1, 1, 1)
    book = parse_workbook(workbook([row("9999M11")], updated="Updated on December 01, 9999"))
    assert book.observations[0].period_end == date(9999, 11, 30)


def test_an_integer_cell_too_large_for_a_float_is_a_world_bank_error():
    with pytest.raises(WorldBankOilError, match="^Unexpected price precision or magnitude$") as raised:
        parse_workbook(huge_integer_cell_workbook())
    assert type(raised.value) is WorldBankOilError and "999" not in str(raised.value)


def test_a_workbook_where_brent_and_wti_publish_nothing_is_not_a_valid_source():
    all_missing = [row(k, "…", "…") for k in ("2026M09", "2026M10")]
    with pytest.raises(WorldBankOilError, match="^No published Brent or WTI observations$"):
        parse_workbook(workbook(all_missing), today=NOW.date())


@pytest.mark.parametrize("updated", ["Updated on May 99, 2026", "Updated on May 01, 0000", "Updated on February 30, 2026"])
def test_malformed_but_pattern_matching_publication_dates_stay_world_bank_errors(updated):
    with pytest.raises(WorldBankOilError, match="Unreadable 'Updated on' date"):
        parse_workbook(workbook(updated=updated))


@pytest.mark.parametrize("value", [date(2026, 1, 1), datetime(2026, 1, 1), True, "70.5", float("nan")])
def test_other_unusable_cells_stay_world_bank_errors(value):
    with pytest.raises(WorldBankOilError):
        parse_workbook(workbook(make_rows(**{"2026M10": (value, 97.7)})))


@pytest.mark.parametrize("name", list(LAZY))
def test_lazily_decoded_malformed_cells_are_world_bank_errors(name):
    with pytest.raises(WorldBankOilError, match="^Workbook could not be read$") as raised:
        parse_workbook(cell_xml_workbook(LAZY[name]))
    assert type(raised.value) is WorldBankOilError and raised.value.__cause__ is not None  # the library error is kept as the cause


def test_the_workbook_is_closed_when_lazy_decoding_fails_and_when_it_succeeds(monkeypatch):
    import openpyxl
    real, closed = openpyxl.load_workbook, []

    def tracking(*a, **k):
        book = real(*a, **k)
        original = book.close
        book.close = lambda: (closed.append(True), original())[1]
        return book
    monkeypatch.setattr(openpyxl, "load_workbook", tracking)  # parse_workbook imports it lazily, at call time
    with pytest.raises(WorldBankOilError):
        parse_workbook(cell_xml_workbook(LAZY["not-a-number"]))
    assert closed == [True]
    parse_workbook(workbook())
    assert closed == [True, True]


@pytest.mark.parametrize("location", MALFORMED_LOCATIONS)
@pytest.mark.parametrize("host", ["thedocs.worldbank.org", "www.worldbank.org"], ids=["download", "discovery"])
def test_unresolvable_redirect_targets_are_world_bank_errors(location, host):
    async def go():
        async with redirecting_to(location, host) as c:
            url = await worldbank_oil.discover_workbook_url(c)
            return await worldbank_oil.download_workbook(c, url)
    with pytest.raises(WorldBankOilError, match="^Unexpected World Bank URL$") as raised:
        run(go())
    assert type(raised.value) is WorldBankOilError and "[" not in str(raised.value)


@pytest.mark.parametrize("url", ["https://[", "//[", "https://[zz]/x", "https://thedocs.worldbank.org:abc/x"])
def test_check_url_never_lets_a_url_parsing_error_escape(url):
    with pytest.raises(WorldBankOilError, match="^Unexpected World Bank URL$"):
        worldbank_oil._check_url(url, worldbank_oil.ALLOWED_HOSTS)


def test_corrupt_workbooks_do_not_leak_library_internals():
    with pytest.raises(WorldBankOilError, match="^Workbook could not be read$"):
        parse_workbook(b"PK\x03\x04 not a zip at all")


# ------------------------------------------------------------- source latest: actual published month, not the row or the range
def test_the_source_latest_is_the_newest_published_month_and_the_range_narrows_only_storage(monkeypatch):
    ledger = Ledger(monkeypatch)
    result = importing(date(2026, 1, 1), date(2026, 3, 1), clock=Clock(T1, T2, T3))
    assert result == {"months_requested": 3, "selected": 6, "not_published": 0, "inserted": 6, "already_present": 0}
    assert ledger.events == [
        check(SourceCheckState.SUCCESS, T1, OCT),  # MONTH 2026-10, not the requested 2026-03
        ("attempt", *PAIR, T2, 101),
        ("save", [(2026, 1), (2026, 2), (2026, 3)], 6, date(2026, 11, 3), WORKBOOK_URL, NOW),
        ("finish", 202, T3, IngestionOutcome.SUCCESS, None),
    ]


@pytest.mark.parametrize("latest_row,expected", [
    ((125, "…"), OCT),                                     # A: Brent published, WTI missing
    (("…", 97.7), OCT),                                    # B: Brent missing, WTI published
    (("…", "…"), Observation(ObservationId.month(2026, 9))),  # C: both missing -> the previous published month
], ids=["wti-missing", "brent-missing", "both-missing"])
def test_benchmark_coverage_never_turns_the_source_check_into_an_error(monkeypatch, latest_row, expected):
    ledger = Ledger(monkeypatch)
    book = workbook(make_rows(**{"2026M10": latest_row}))
    assert parse_workbook(book, today=NOW.date()).last_month == date(2026, 10, 1)  # the workbook row exists either way
    importing(http=client(book), clock=Clock(T1, T2, T3))
    assert ledger.events[0] == check(SourceCheckState.SUCCESS, T1, expected)
    assert ledger.names() == ["check", "attempt", "save", "finish"]


def test_the_publication_date_stays_oil_provenance_and_is_never_promoted_to_an_instant(monkeypatch):
    ledger = Ledger(monkeypatch)
    importing(clock=Clock(T1, T2, T3))
    _, _, _, recorded, _ = ledger.events[0]
    assert recorded.latest_observation.published_at is None  # no time or zone is known: no midnight is invented
    assert ledger.events[2][3] == date(2026, 11, 3)  # the store still receives the workbook's "Updated on" date


def test_success_is_recorded_only_after_the_complete_strict_parse(monkeypatch):
    ledger = Ledger(monkeypatch)
    real = job.parse_workbook

    def parse(source, **kw):
        assert ledger.events == [], "nothing may be recorded before the workbook has parsed"
        return real(source, **kw)
    monkeypatch.setattr(job, "parse_workbook", parse)
    importing(clock=Clock(T1, T2, T3))
    assert ledger.names() == ["check", "attempt", "save", "finish"]


def test_a_downloaded_workbook_that_fails_the_parse_is_one_error_and_never_a_success(monkeypatch):
    ledger = Ledger(monkeypatch)
    seen = []
    with pytest.raises(WorldBankOilError):
        importing(http=client(workbook(brent="Crude oil, Brent (Europe)"), seen=seen), clock=Clock(T1))
    assert seen == [PAGE_URL, WORKBOOK_URL]  # both requests succeeded
    assert ledger.events == [check(SourceCheckState.ERROR, T1, code="source.invalid_response")]


# ------------------------------------------------------------------------------------------------------------- source errors
def responding(page=None, book=None):
    """Per-host overrides: a callable returns the response (or raises) for that host."""
    def handler(request):
        if request.url.host == "www.worldbank.org":
            if page:
                return page(request)
            return httpx.Response(200, content=PAGE_HTML.encode(), headers={"content-type": "text/html"})
        if book:
            return book(request)
        return httpx.Response(200, content=workbook(), headers={"content-type": XLSX_TYPE})
    return mock_client(handler)


def connect_error(request):
    raise httpx.ConnectError("refused", request=request)


def timeout(request):
    raise httpx.ReadTimeout("slow", request=request)


@pytest.mark.parametrize("http", [
    lambda: responding(page=lambda r: httpx.Response(503, text="upstream body")),
    lambda: responding(book=lambda r: httpx.Response(503, text="upstream body")),
    lambda: responding(page=connect_error),
    lambda: responding(book=connect_error),
    lambda: responding(book=lambda r: httpx.Response(500)),
    lambda: responding(book=lambda r: httpx.Response(404)),
    lambda: responding(book=timeout),
    # httpx itself refuses some malformed Location headers while reading the response, before the adapter sees them: a protocol
    # error from the HTTP client, so source.http_error (targets that reach the adapter's resolution are source.invalid_response).
    lambda: responding(book=lambda r: httpx.Response(302, headers={"location": "https://[zz]/x"})),
], ids=["discovery-503", "workbook-503", "discovery-transport", "workbook-transport", "workbook-500", "workbook-404",
        "workbook-timeout", "httpx-rejected-location"])
def test_http_failures_are_one_http_error_check_without_attempt_or_store(monkeypatch, http):
    ledger = Ledger(monkeypatch)
    with pytest.raises(httpx.HTTPError):
        importing(http=http(), clock=Clock(T1))
    assert ledger.events == [check(SourceCheckState.ERROR, T1, code="source.http_error")]


def huge_body(request):
    return httpx.Response(200, content=b"PK" + b"0" * 64, headers={"content-type": XLSX_TYPE})


@pytest.mark.parametrize("http,small_cap", [
    (lambda: client(page="<html>no workbook link</html>"), False),
    (lambda: responding(book=lambda r: httpx.Response(302, headers={"location": "https://evil.example/x.xlsx"})), False),
    (lambda: responding(book=lambda r: httpx.Response(200, content=workbook(), headers={"content-type": "text/html"})), False),
    (lambda: responding(book=huge_body), True),
    (lambda: client(book=b"PK\x03\x04 corrupt"), False),
    (lambda: client(book=b"not a zip"), False),
    (lambda: client(book=workbook(brent="Crude oil, Brent (Europe)")), False),
    (lambda: client(book=workbook([row("0000M01")], updated="Updated on January 31, 2000")), False),
    (lambda: client(book=workbook([row(k, "…", "…") for k in ("2026M09", "2026M10")])), False),
    (lambda: client(book=huge_integer_cell_workbook()), False),
    (lambda: client(book=cell_xml_workbook(LAZY["not-a-number"])), False),
    (lambda: client(book=cell_xml_workbook(LAZY["5001-digits"])), False),
    (lambda: redirecting_to("https://["), False),
    (lambda: redirecting_to("//["), False),
    (lambda: redirecting_to("//[", host="www.worldbank.org"), False),
], ids=["no-link", "unsafe-redirect", "wrong-media", "oversized", "malformed-xlsx", "not-xlsx", "layout", "month-key",
        "all-missing", "huge-number", "lazy-not-a-number", "lazy-5001-digits", "redirect-https-bracket",
        "redirect-relative-bracket", "discovery-redirect-relative-bracket"])
def test_invalid_sources_are_one_invalid_response_check_without_attempt_or_store(monkeypatch, http, small_cap):
    if small_cap:
        monkeypatch.setattr(worldbank_oil, "MAX_XLSX_BYTES", 16)
    ledger = Ledger(monkeypatch)
    with pytest.raises(WorldBankOilError):
        importing(http=http(), clock=Clock(T1))
    assert ledger.events == [check(SourceCheckState.ERROR, T1, code="source.invalid_response")]


# -------------------------------------------------------------------------------------------------------------- range errors
@pytest.mark.parametrize("dry_run", [False, True])
def test_a_reversed_range_fails_before_any_request_or_evidence(monkeypatch, dry_run):
    ledger = Ledger(monkeypatch)
    seen = []
    with pytest.raises(job.BackfillError, match="--from must not be after --to"):
        importing(date(2026, 3, 1), date(2026, 1, 1), http=client(seen=seen), clock=Clock(), dry_run=dry_run)
    assert seen == [] and ledger.events == []


@pytest.mark.parametrize("start,end", [(date(2026, 12, 1), None), (date(1900, 1, 1), None), (date(2026, 9, 1), date(2026, 12, 1))])
def test_a_range_error_found_after_the_parse_keeps_the_success_and_starts_no_attempt(monkeypatch, start, end):
    ledger = Ledger(monkeypatch)
    with pytest.raises(job.BackfillError):
        importing(start, end, clock=Clock(T1))
    assert ledger.events == [check(SourceCheckState.SUCCESS, T1, OCT)]  # a caller error is not a source error


def test_a_range_holding_only_missing_cells_records_the_success_and_starts_no_attempt(monkeypatch):
    ledger = Ledger(monkeypatch)
    book = workbook(make_rows(**{"2026M02": ("…", "…")}))
    result = importing(date(2026, 2, 1), date(2026, 2, 1), http=client(book), clock=Clock(T1))
    assert result == {"months_requested": 1, "selected": 0, "not_published": 2, "inserted": 0, "already_present": 0}
    assert ledger.events == [check(SourceCheckState.SUCCESS, T1, OCT)]


# ----------------------------------------------------------------------------------------------------------- store outcomes
def test_a_repeat_import_is_a_successful_no_op(monkeypatch):
    ledger = Ledger(monkeypatch, save_result=(0, 6))
    result = importing(clock=Clock(T1, T2, T3))
    assert (result["inserted"], result["already_present"]) == (0, 6)
    assert ledger.events[-1] == ("finish", 202, T3, IngestionOutcome.SUCCESS, None)


def test_a_conflict_is_a_store_conflict_and_the_original_propagates(monkeypatch):
    conflict = OilConflictError(2)
    ledger = Ledger(monkeypatch, fail={"save": conflict})
    with pytest.raises(OilConflictError) as raised:
        importing(clock=Clock(T1, T2, T3))
    assert raised.value is conflict
    assert ledger.names() == ["check", "attempt", "save", "finish"]
    assert ledger.events[-1] == ("finish", 202, T3, IngestionOutcome.ERROR, "store.conflict")


def test_any_other_store_failure_is_a_store_error_and_the_original_propagates(monkeypatch):
    boom = RuntimeError("postgresql://u:SECRET@h/db 125.0")
    ledger = Ledger(monkeypatch, fail={"save": boom})
    with pytest.raises(RuntimeError) as raised:
        importing(clock=Clock(T1, T2, T3))
    assert raised.value is boom
    assert ledger.events[-1] == ("finish", 202, T3, IngestionOutcome.ERROR, "store.error")
    assert "SECRET" not in repr(ledger.events) and "125.0" not in repr(ledger.events)


# ---------------------------------------------------------------------------------------------------------- ledger failures
def test_a_failed_success_check_stops_before_the_attempt_and_the_store(monkeypatch):
    ledger = Ledger(monkeypatch, fail={"check": RuntimeError("ledger down")})
    with pytest.raises(RuntimeError, match="ledger down"):
        importing(clock=Clock(T1))
    assert ledger.names() == ["check"]


def test_a_failed_attempt_stops_before_the_store(monkeypatch):
    ledger = Ledger(monkeypatch, fail={"attempt": RuntimeError("ledger down")})
    with pytest.raises(RuntimeError, match="ledger down"):
        importing(clock=Clock(T1, T2))
    assert ledger.names() == ["check", "attempt"]


def test_a_failed_terminal_success_fails_the_job_and_leaves_the_attempt_open(monkeypatch):
    ledger = Ledger(monkeypatch, fail={"finish": RuntimeError("ledger down")})
    with pytest.raises(RuntimeError, match="ledger down"):
        importing(clock=Clock(T1, T2, T3))
    assert ledger.names() == ["check", "attempt", "save", "finish"]  # the rows may be committed; nothing is compensated


def test_a_failed_terminal_error_propagates_chained_to_the_store_failure(monkeypatch):
    conflict = OilConflictError(1)
    Ledger(monkeypatch, fail={"save": conflict, "finish": RuntimeError("ledger down")})
    with pytest.raises(RuntimeError, match="ledger down") as raised:
        importing(clock=Clock(T1, T2, T3))
    assert raised.value.__context__ is conflict


def test_a_failed_source_error_record_propagates_chained_to_the_source_failure(monkeypatch):
    Ledger(monkeypatch, fail={"check": RuntimeError("ledger down")})
    with pytest.raises(RuntimeError, match="ledger down") as raised:
        importing(http=client(book=b"not a zip"), clock=Clock(T1))
    assert isinstance(raised.value.__context__, WorldBankOilError)


# ------------------------------------------------------------------------------------------------------------------ dry run
def test_a_dry_run_never_touches_postgresql_for_valid_or_invalid_sources(monkeypatch):
    forbid_database(monkeypatch)
    seen = []
    result = importing(http=client(seen=seen), dry_run=True)
    assert seen == [PAGE_URL, WORKBOOK_URL]  # it still discovers, downloads, validates and parses
    assert result == {"months_requested": 3, "selected": 6, "not_published": 0, "inserted": 0, "already_present": 0}
    with pytest.raises(WorldBankOilError):
        importing(http=client(book=b"not a zip"), dry_run=True)
    with pytest.raises(httpx.HTTPError):
        importing(http=responding(page=lambda r: httpx.Response(503)), dry_run=True)
    with pytest.raises(job.BackfillError):
        importing(date(2026, 12, 1), None, dry_run=True)


@pytest.mark.parametrize("http", [
    lambda: client(book=cell_xml_workbook(LAZY["not-a-number"])),
    lambda: client(book=cell_xml_workbook(LAZY["5001-digits"])),
    lambda: redirecting_to("https://["),
    lambda: redirecting_to("//["),
], ids=["lazy-not-a-number", "lazy-5001-digits", "redirect-https-bracket", "redirect-relative-bracket"])
def test_a_dry_run_of_a_malformed_source_raises_without_any_database_access(monkeypatch, http):
    forbid_database(monkeypatch)
    for name in ("fetch_latest_source_check", "fetch_ingestion_timestamps"):  # nor any ledger read
        monkeypatch.setattr(data_observability, name, lambda *a, _n=name, **k: pytest.fail(f"dry run must not call {_n}"))
    with pytest.raises(WorldBankOilError):
        importing(http=http(), dry_run=True)


# ------------------------------------------------------------------------------------------------------------- event clock
def test_without_a_clock_a_fixed_now_stamps_every_event(monkeypatch):
    ledger = Ledger(monkeypatch)
    importing()
    assert [e[3] for e in ledger.events[:1]] == [SourceCheck(SourceCheckState.SUCCESS, NOW, OCT)]
    assert ledger.events[1][3] == NOW and ledger.events[3][2] == NOW


def test_without_now_or_clock_the_system_utc_clock_is_read_at_each_event(monkeypatch):
    ledger = Ledger(monkeypatch)
    before = datetime.now(UTC)
    run(job.run_import(date(2026, 1, 1), date(2026, 3, 1), client=client()))
    after = datetime.now(UTC)
    times = [ledger.events[0][3].checked_at, ledger.events[1][3], ledger.events[2][5], ledger.events[3][2]]
    assert all(t.tzinfo is not None and t.utcoffset().total_seconds() == 0 for t in times)
    assert before <= times[0] <= times[1] <= times[3] <= after and before <= times[2] <= after


def test_every_database_call_runs_off_the_event_loop_thread(monkeypatch):
    ledger = Ledger(monkeypatch)
    loop_threads = []

    async def go():
        loop_threads.append(threading.get_ident())
        return await job.run_import(date(2026, 1, 1), date(2026, 3, 1), client=client(), now=NOW)
    run(go())
    assert len(ledger.threads) == 4 and loop_threads[0] not in ledger.threads


# --------------------------------------------------------------------------------------------------------------------- CLI
def test_cli_output_is_unchanged_and_never_prints_ledger_state(monkeypatch, capsys):
    Ledger(monkeypatch)
    monkeypatch.setattr(job, "new_client", lambda: client())
    assert job.main(["--from", "2026-01", "--to", "2026-03"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "months_requested=3 selected=6 not_published=0 inserted=6 already_present=0\n" and captured.err == ""


def test_cli_stderr_for_a_recorded_source_failure_stays_safe(monkeypatch, capsys):
    ledger = Ledger(monkeypatch)
    monkeypatch.setattr(job, "new_client", lambda: client(book=b"PK\x03\x04 corrupt"))
    assert job.main(["--from", "2026-01"]) == 1
    captured = capsys.readouterr()
    assert captured.err == "import failed: Workbook could not be read\n" and captured.out == ""
    assert ledger.names() == ["check"] and ledger.events[0][4] == "source.invalid_response"


# ------------------------------------------------------------------------------------------------------------------- scope
def test_keys_and_vocabulary_are_stable_constants():
    assert (job.OBSERVABILITY_DATASET_KEY, job.OBSERVABILITY_SOURCE_KEY) == PAIR
    assert (job.SOURCE_HTTP_ERROR, job.SOURCE_INVALID_RESPONSE, job.STORE_CONFLICT, job.STORE_ERROR) == (
        "source.http_error", "source.invalid_response", "store.conflict", "store.error")


def test_no_freshness_evaluation_and_the_adapter_records_nothing():
    job_source = inspect.getsource(job)
    assert "evaluate_freshness" not in job_source and "FreshnessPolicy" not in job_source and "NO_PUBLICATION" not in job_source
    adapter = inspect.getsource(worldbank_oil)
    assert "data_observability" not in adapter and "data_freshness" not in adapter
