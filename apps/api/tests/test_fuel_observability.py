"""Offline tests for the fourth observability producer: the manual ERB "Pump and Wholesale Prices" archive importer
(backfill_fuel), plus the adapter hardening it relies on (source-controlled decode/URL/date/archive failures surface as
FuelArchiveError; an oversized number is a counted cell rejection). SYNTHETIC media listings, ZIPs and workbooks through
httpx.MockTransport; the ledger and the Fuel store are replaced by a recorder, so no database or network is used. The
real-PostgreSQL proof is in test_fuel_observability_db.py."""

import asyncio
import decimal
import inspect
import io
import struct
import threading
import zipfile
from datetime import date, datetime, timezone
from decimal import Decimal

import httpx
import pytest

from app.jobs import backfill_fuel as job
from app.services import data_observability, erb_fuel, fuel_store
from app.services.data_freshness import Observation, ObservationId, SourceCheck, SourceCheckState
from app.services.data_observability import IngestionOutcome
from app.services.erb_fuel import FuelArchiveError, normalize_price, parse_workbook
from app.services.fuel_store import FuelConflictError
from test_fuel import NOW, workbook, zip_of

UTC = timezone.utc
PAIR = ("fuel.prices.monthly", "erb.pump_wholesale_archive")
MONTH_NAMES = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October"]
# Retail 2026-01 .. 2026-10, every product published: 10 records, 50 usable rows.
ARCHIVE = [(2026, name, 20.0 + i, 21.0 + i, 22.0 + i, 23.0 + i, 24.0 + i) for i, name in enumerate(MONTH_NAMES)]
OCT = Observation(ObservationId.month(2026, 10))
SEP = Observation(ObservationId.month(2026, 9))
T1, T2, T3 = (datetime(2026, 11, 20, 10, 0, s, tzinfo=UTC) for s in (1, 2, 3))
URL = "https://www.erb.org.zm/wp-content/uploads/files/PUMP-AND-WHOLESALE-PRICES-2012-2027.zip"
OLDER = "https://www.erb.org.zm/wp-content/uploads/files/PUMP-AND-WHOLESALE-PRICES-OLD.zip"
LISTING = [{"date": "2026-10-08T16:57:47", "source_url": URL, "mime_type": "application/zip"}]
DB_CALLS = ("record_source_check", "start_ingestion_attempt", "finish_ingestion_attempt", "save_fuel_prices")
JAN_TO_MAR = (date(2026, 1, 1), date(2026, 3, 31))


def run(coro):
    return asyncio.run(coro)


def archive(retail=ARCHIVE, wholesale=()):
    return zip_of({"PUMP AND WHOLESALE PRICES.xlsx": workbook(retail=retail, wholesale=wholesale)})


def serving(zip_bytes=None, *, listing=None, listing_body=None, media=None, download=None, seen=None):
    """ERB media API + archive download. `media`/`download` override a host's response (a callable may raise)."""
    zip_bytes = archive() if zip_bytes is None else zip_bytes

    def handler(request):
        if seen is not None:
            seen.append(request.url.path)
        if "wp-json" in str(request.url):
            if media:
                return media(request)
            if listing_body is not None:
                return httpx.Response(200, content=listing_body, headers={"content-type": "application/json"})
            return httpx.Response(200, json=LISTING if listing is None else listing)
        if download:
            return download(request)
        return httpx.Response(200, content=zip_bytes)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class Clock:
    def __init__(self, *instants):
        self.instants = list(instants)

    def __call__(self):
        assert self.instants, "the event clock was read more often than expected"
        return self.instants.pop(0)


class Ledger:
    """Stands in for the ledger and the Fuel store; records every call in order. `fail` maps an event name to an exception."""

    def __init__(self, monkeypatch, *, save_result=(15, 0), fail=None):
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

    def save_fuel_prices(self, rows, *, retrieved_at, source_url, engine=None):
        self._note(("save", sorted({(r.effective_date.year, r.effective_date.month) for r in rows}), len(rows), source_url,
                    retrieved_at), "save")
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
    for name in ("fetch_latest_source_check", "fetch_ingestion_timestamps"):
        monkeypatch.setattr(data_observability, name, lambda *a, _n=name, **k: pytest.fail(f"dry run must not call {_n}"))
    monkeypatch.setattr(data_observability, "get_engine", lambda: pytest.fail("dry run must not reach PostgreSQL"))
    monkeypatch.setattr(fuel_store, "get_engine", lambda: pytest.fail("dry run must not reach PostgreSQL"))


def importing(start=JAN_TO_MAR[0], end=JAN_TO_MAR[1], *, http=None, clock=None, dry_run=False, now=NOW):
    return run(job.run_backfill(start, end, dry_run=dry_run, client=http or serving(), now=now, clock=clock))


def check(state, at, observation=None, code=None):
    return ("check", *PAIR, SourceCheck(state, at, observation), code)


def huge_integer_cell_xlsx() -> bytes:
    """A real XLSX whose 2026-10 retail Petrol cell is a 400-digit integer (openpyxl reads it as a Python int; it cannot write
    one), beside usable cells."""
    marker = 424242
    rows = [*ARCHIVE[:9], (2026, "October", marker, 33.27, 29.76, 31.85, 33.27)]
    source = io.BytesIO(workbook(retail=rows))
    out = io.BytesIO()
    with zipfile.ZipFile(source) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            data = src.read(info.filename)
            if info.filename.startswith("xl/worksheets/") and f"<v>{marker}</v>".encode() in data:
                assert data.count(f"<v>{marker}</v>".encode()) == 1
                data = data.replace(f"<v>{marker}</v>".encode(), b"<v>" + b"9" * 400 + b"</v>")
            dst.writestr(info, data)
    return out.getvalue()


def outer_zip(*, flag=None, method=None, corrupt=False) -> bytes:
    """The archive ZIP with its single member's headers patched (encryption flag, compression method) or its deflate stream
    corrupted: zipfile then fails while decoding the member, not while opening the archive."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("x.xlsx", workbook(retail=ARCHIVE))
    b = bytearray(out.getvalue())
    central = b.rfind(b"PK\x01\x02")  # the outer central directory is the last one (the member holds its own)
    if flag is not None:
        struct.pack_into("<H", b, 6, flag)
        struct.pack_into("<H", b, central + 8, flag)
    if method is not None:
        struct.pack_into("<H", b, 8, method)
        struct.pack_into("<H", b, central + 10, method)
    if corrupt:
        start = 30 + len("x.xlsx")
        b[start + 10:start + 60] = bytes(range(50))
    return bytes(b)


def bad_utf8_name_zip(name: bytes, payload: bytes) -> bytes:
    """A one-member ZIP whose member name is flagged UTF-8 (general-purpose bit 11, 0x800) but holds invalid UTF-8 bytes in both
    the local and the central header: zipfile fails decoding the name while it reads the directory."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("Q" * len(name), payload)
    b = bytearray(out.getvalue())
    for header, flag_at, name_at in ((0, 6, 30), (b.rfind(b"PK\x01\x02"), 8, 46)):
        struct.pack_into("<H", b, header + flag_at, struct.unpack_from("<H", b, header + flag_at)[0] | 0x800)
        b[header + name_at:header + name_at + len(name)] = name
    return bytes(b)


A_URL = "https://www.erb.org.zm/wp-content/uploads/files/PUMP-AND-WHOLESALE-PRICES-A.zip"
B_URL = "https://www.erb.org.zm/wp-content/uploads/files/PUMP-AND-WHOLESALE-PRICES-B.zip"
SAME_DATE = "2026-10-01T10:00:00"
AMBIGUOUS = [{"date": SAME_DATE, "source_url": A_URL}, {"date": SAME_DATE, "source_url": B_URL}]
BAD_OUTER = bad_utf8_name_zip(b"x\xff.xlsx", workbook(retail=ARCHIVE))
BAD_INNER = zip_of({"x.xlsx": bad_utf8_name_zip(b"[Content_Types\xff.xml", b"<x/>")})


MEMBER_FAILURES = {"encrypted": {"flag": 1}, "unsupported-method": {"method": 99}, "bzip2-garbage": {"method": 12},
                   "corrupt-deflate": {"corrupt": True}}


# ---------------------------------------------------------------- adapter hardening (source-controlled -> FuelArchiveError)
@pytest.mark.parametrize("body", [b"{not json", b'["\xff\xfe"]', b"[" * 200000 + b"]" * 200000], ids=["malformed", "utf8", "nesting"])
def test_an_undecodable_media_listing_is_a_fuel_archive_error(body):
    with pytest.raises(FuelArchiveError, match="^Unexpected media listing$") as raised:
        run(erb_fuel.fetch_archive(serving(listing_body=body)))
    assert type(raised.value) is FuelArchiveError


@pytest.mark.parametrize("url", ["https://[", "//[", "https://[zz]/PUMP-AND-WHOLESALE-PRICES.zip"])
def test_an_unparseable_media_url_is_never_the_erb_host(url):
    assert erb_fuel._is_erb_url(url) is False
    with pytest.raises(FuelArchiveError, match="^Official archive not found$") as raised:
        run(erb_fuel.fetch_archive(serving(listing=[{"date": "2026-10-08T16:57:47", "source_url": url}])))
    assert "[" not in str(raised.value)
    found = run(erb_fuel.fetch_archive(serving(listing=[{"date": "2026-11-08T16:57:47", "source_url": url}, *LISTING])))
    assert found[1] == URL  # a malformed sibling is skipped like any other non-ERB URL, never chosen


def test_the_erb_host_check_stays_strict():
    assert erb_fuel._is_erb_url(URL)
    for url in (URL.replace("https", "http"), URL.replace("www.erb.org.zm", "www.erb.org.zm:443"),
                URL.replace("www.erb.org.zm", "u@www.erb.org.zm"), URL.replace("www.erb.org.zm", "erb.org.zm"), None, 5):
        assert not erb_fuel._is_erb_url(url)


@pytest.mark.parametrize("bad", [None, "", "October 2026", "zzzz", 20261108, "2026-13-45T99:99:99", "2026-10-08",
                                 "2026-10-08T16:57:47Z"])
def test_a_malformed_candidate_date_fails_closed_instead_of_winning_by_string_order(bad):
    listing = [*LISTING, {"date": bad, "source_url": OLDER}]
    with pytest.raises(FuelArchiveError, match="^Unexpected media listing date$"):
        run(erb_fuel.fetch_archive(serving(listing=listing)))


def test_the_newest_well_formed_candidate_is_selected_and_non_candidates_are_ignored():
    listing = [{"date": "2025-01-02T03:04:05", "source_url": OLDER}, *LISTING,
               {"date": "not even a date", "source_url": "https://www.erb.org.zm/other.zip"}]  # not a candidate: never parsed
    assert run(erb_fuel.fetch_archive(serving(listing=listing)))[1] == URL
    assert run(erb_fuel.fetch_archive(serving(listing=[*LISTING, {"date": "2026-12-01T00:00:00", "source_url": OLDER}])))[1] == OLDER


@pytest.mark.parametrize("listing", [AMBIGUOUS, AMBIGUOUS[::-1]], ids=["A-then-B", "B-then-A"])
def test_distinct_archives_at_the_newest_date_are_ambiguous_whatever_the_listing_order(listing):
    seen = []
    with pytest.raises(FuelArchiveError, match="^Ambiguous newest ERB fuel archive$") as raised:
        run(erb_fuel.fetch_archive(serving(listing=listing, seen=seen)))
    assert "erb.org.zm" not in str(raised.value)
    assert len(seen) == 1 and "wp-json" in seen[0]  # neither ambiguous archive is downloaded


def test_an_exact_duplicate_entry_is_not_ambiguous():
    seen = []
    duplicate = [{"date": SAME_DATE, "source_url": A_URL}, {"date": SAME_DATE, "source_url": A_URL}]
    assert run(erb_fuel.fetch_archive(serving(listing=duplicate, seen=seen)))[1] == A_URL
    assert len(seen) == 2


def test_an_older_archive_sharing_no_date_with_the_newest_is_not_ambiguous():
    listing = [*AMBIGUOUS, {"date": "2026-10-02T00:00:00", "source_url": URL}]  # the tie is not at the newest date
    assert run(erb_fuel.fetch_archive(serving(listing=listing)))[1] == URL


def test_a_large_general_value_normalizes_exactly():
    assert normalize_price(1e26, "General") == Decimal("100000000000000000000000000.00")
    assert str(normalize_price(1e26, "General")) == "100000000000000000000000000.00"


@pytest.mark.parametrize("prec", [1, 3, 28, 400])
def test_general_normalization_does_not_depend_on_the_ambient_decimal_context(prec):
    expected = {(1e26, "General"): "100000000000000000000000000.00", (1234.5, "General"): "1234.50", (5, "General"): "5.00",
                (0.5, "General"): "0.50", (3.123456, "General"): "3.123456", (31.46, "0.00"): "31.46"}
    with decimal.localcontext() as ctx:
        ctx.prec = prec
        assert {k: str(normalize_price(*k)) for k in expected} == expected
        assert decimal.getcontext().prec == prec  # never changed by the normalizer
    assert decimal.getcontext().prec == 28


def test_a_large_general_cell_survives_beside_its_siblings():
    october = (2026, "October", 1e26, 33.27, 29.76, 31.85, 33.27)
    rows, stats = parse_workbook(workbook(retail=[*ARCHIVE[:9], october], fmt="General"))
    oct_rows = {r.product: r.price_zmw for r in rows if r.effective_date == date(2026, 10, 1)}
    assert oct_rows == {"PETROL": Decimal("100000000000000000000000000.00"), "DIESEL": Decimal("33.27"),
                        "KEROSENE": Decimal("29.76"), "JET_A1": Decimal("31.85"), "LSGO": Decimal("33.27")}
    assert (stats.invalid_value_cells, len(rows)) == (0, 50)


def test_corrupt_utf8_member_names_are_bounded_at_each_zip_boundary():
    with pytest.raises(FuelArchiveError, match="^Archive could not be read$") as outer:
        erb_fuel._extract_xlsx(BAD_OUTER)
    with pytest.raises(FuelArchiveError, match="^Workbook could not be read$") as inner:
        erb_fuel._extract_xlsx(BAD_INNER)
    for raised in (outer, inner):
        assert type(raised.value) is FuelArchiveError and isinstance(raised.value.__cause__, UnicodeDecodeError)
        assert "\\xff" not in str(raised.value) and "Content_Types" not in str(raised.value)


def test_valid_unicode_member_names_are_still_extracted():
    xlsx = workbook(retail=ARCHIVE)
    assert erb_fuel._extract_xlsx(zip_of({"Prix_ÉRB_2026_ľ.xlsx": xlsx})) == xlsx


@pytest.mark.parametrize("fmt", ["0.00", "General"])
def test_an_integer_too_large_for_a_float_is_a_counted_cell_rejection(fmt):
    with pytest.raises(erb_fuel._InvalidValue):
        normalize_price(10 ** 400, fmt)


def test_an_oversized_number_cell_is_counted_and_the_rest_of_the_archive_survives():
    rows, stats = parse_workbook(huge_integer_cell_xlsx())
    assert stats.invalid_value_cells == 1 and len(rows) == 49  # never a whole-workbook failure
    assert not [r for r in rows if r.effective_date == date(2026, 10, 1) and r.product == "PETROL"]


@pytest.mark.parametrize("name", list(MEMBER_FAILURES))
def test_archive_member_decoding_failures_are_fuel_archive_errors(name):
    with pytest.raises(FuelArchiveError, match="^Archive could not be read$") as raised:
        erb_fuel._extract_xlsx(outer_zip(**MEMBER_FAILURES[name]))
    assert type(raised.value) is FuelArchiveError and raised.value.__cause__ is not None


def test_the_workbook_is_closed_after_success_and_after_a_layout_failure(monkeypatch):
    import openpyxl
    real, closed = openpyxl.load_workbook, []

    def tracking(*a, **k):
        book = real(*a, **k)
        original = book.close
        book.close = lambda: (closed.append(True), original())[1]
        return book
    monkeypatch.setattr(openpyxl, "load_workbook", tracking)  # parse_workbook imports it lazily, at call time
    parse_workbook(workbook(retail=ARCHIVE))
    with pytest.raises(FuelArchiveError, match="Unexpected worksheet header"):
        parse_workbook(workbook(retail=ARCHIVE, retail_head=["Year", "Month", "Petrol"]))
    assert closed == [True, True]


@pytest.mark.parametrize("repl", [b"not-a-number", b"9" * 5001, b"nan"])
def test_undecodable_worksheet_xml_stays_inside_the_workbook_boundary(repl):
    """Full (not read-only) loading decodes every cell inside load_workbook, so these never escaped; pinned here."""
    source = io.BytesIO(workbook(retail=[(2026, "October", 424242, 33.27, 29.76, 31.85, 33.27)]))
    out = io.BytesIO()
    with zipfile.ZipFile(source) as src, zipfile.ZipFile(out, "w") as dst:
        for info in src.infolist():
            data = src.read(info.filename)
            dst.writestr(info, data.replace(b"<v>424242</v>", b"<v>" + repl + b"</v>"))
    with pytest.raises(FuelArchiveError, match="^Workbook could not be read$"):
        parse_workbook(out.getvalue())


# --------------------------------------------- source latest: newest usable month, independent of the range and of raw rows
def test_the_source_latest_is_the_archive_wide_month_and_the_range_narrows_only_storage(monkeypatch):
    ledger = Ledger(monkeypatch)
    result = importing(clock=Clock(T1, T2, T3))
    assert result == {"records_examined": 10, "valid_rows": 50, "in_range": 15, "missing_cells": 0, "hidden_precision_cells": 0,
                      "invalid_value_cells": 0, "ambiguous_duplicate_cells": 0, "inserted": 15, "already_present": 0,
                      "conflicts": 0}
    assert ledger.events == [
        check(SourceCheckState.SUCCESS, T1, OCT),  # MONTH 2026-10, not the requested 2026-03
        ("attempt", *PAIR, T2, 101),
        ("save", [(2026, 1), (2026, 2), (2026, 3)], 15, URL, NOW),
        ("finish", 202, T3, IngestionOutcome.SUCCESS, None),
    ]
    assert ledger.events[0][3].latest_observation.published_at is None  # the media date is not a publication time


def test_a_partially_covered_latest_month_still_records_that_month(monkeypatch):
    ledger = Ledger(monkeypatch)
    october = [(2026, "October", 31.46, "-", "junk", 31.857, 33.27),   # valid, missing, invalid, hidden precision, valid
               (2026, "October", "-", "-", "-", "-", 40.0)]             # LSGO now ambiguous (33.27 vs 40.0)
    wholesale = [(2026, "October", "junk", "-", None, None, None, None, None, None)]
    result = importing(http=serving(archive(retail=[*ARCHIVE[:9], *october], wholesale=wholesale)), clock=Clock(T1, T2, T3))
    assert (result["missing_cells"], result["invalid_value_cells"], result["hidden_precision_cells"],
            result["ambiguous_duplicate_cells"]) == (9, 2, 1, 1)  # quality counters are reported, never a source failure
    assert ledger.events[0] == check(SourceCheckState.SUCCESS, T1, OCT)  # PETROL October survives


def test_a_latest_raw_month_with_no_usable_observation_records_the_previous_month(monkeypatch):
    ledger = Ledger(monkeypatch)
    october = [(2026, "October", "-", "junk", 31.857, "-", None)]
    rows, _ = parse_workbook(workbook(retail=[*ARCHIVE[:9], *october]))
    assert max(r.effective_date for r in rows) == date(2026, 9, 1)  # the October worksheet row is not an observation
    importing(http=serving(archive(retail=[*ARCHIVE[:9], *october])), clock=Clock(T1, T2, T3))
    assert ledger.events[0] == check(SourceCheckState.SUCCESS, T1, SEP)


@pytest.mark.parametrize("retail", [[], [(2026, "October", "-", "-", "junk", 31.857, None)]], ids=["header-only", "all-unusable"])
def test_an_archive_without_any_usable_observation_is_an_invalid_response(monkeypatch, retail):
    ledger = Ledger(monkeypatch)
    with pytest.raises(FuelArchiveError, match="^No usable fuel observations in the archive$"):
        importing(http=serving(archive(retail=retail)), clock=Clock(T1))
    assert ledger.events == [check(SourceCheckState.ERROR, T1, code="source.invalid_response")]


def test_success_is_recorded_only_after_the_complete_parse(monkeypatch):
    ledger = Ledger(monkeypatch)
    real = erb_fuel.parse_workbook

    def parse(source):
        assert ledger.events == [], "nothing may be recorded before the archive has parsed"
        return real(source)
    monkeypatch.setattr(erb_fuel, "parse_workbook", parse)
    importing(clock=Clock(T1, T2, T3))
    assert ledger.names() == ["check", "attempt", "save", "finish"]


# ------------------------------------------------------------------------------------------------------------- source errors
def connect_error(request):
    raise httpx.ConnectError("refused", request=request)


def timeout(request):
    raise httpx.ReadTimeout("slow", request=request)


@pytest.mark.parametrize("http", [
    lambda: serving(media=lambda r: httpx.Response(503, text="upstream body")),
    lambda: serving(media=connect_error),
    lambda: serving(download=lambda r: httpx.Response(404)),
    lambda: serving(download=lambda r: httpx.Response(500)),
    lambda: serving(download=timeout),
], ids=["media-503", "media-transport", "archive-404", "archive-500", "archive-timeout"])
def test_http_failures_are_one_http_error_check_without_attempt_or_store(monkeypatch, http):
    ledger = Ledger(monkeypatch)
    with pytest.raises(httpx.HTTPError):
        importing(http=http(), clock=Clock(T1))
    assert ledger.events == [check(SourceCheckState.ERROR, T1, code="source.http_error")]


INVALID_SOURCES = {
    "malformed-json": lambda: serving(listing_body=b"{not json"),
    "nested-json": lambda: serving(listing_body=b"[" * 200000 + b"]" * 200000),
    "listing-not-a-list": lambda: serving(listing={"a": 1}),
    "malformed-url": lambda: serving(listing=[{"date": "2026-10-08T16:57:47", "source_url": "https://["}]),
    "no-archive": lambda: serving(listing=[]),
    "malformed-date": lambda: serving(listing=[*LISTING, {"date": None, "source_url": OLDER}]),
    "corrupt-zip": lambda: serving(b"garbage"),
    "unexpected-contents": lambda: serving(zip_of({"a.xlsx": b"x", "b.xlsx": b"y"})),
    "member-encrypted": lambda: serving(outer_zip(flag=1)),
    "member-corrupt-deflate": lambda: serving(outer_zip(corrupt=True)),
    "corrupt-xlsx": lambda: serving(zip_of({"x.xlsx": b"PK\x03\x04 corrupt"})),
    "structural": lambda: serving(zip_of({"x.xlsx": workbook(retail=ARCHIVE, retail_name="Prices")})),
    "all-unusable": lambda: serving(archive(retail=[(2026, "October", "-", "-", "-", "-", "-")])),
    "ambiguous-newest-archive": lambda: serving(listing=AMBIGUOUS),
    "outer-bad-utf8-name": lambda: serving(BAD_OUTER),
    "inner-bad-utf8-name": lambda: serving(BAD_INNER),
}


@pytest.mark.parametrize("name", list(INVALID_SOURCES))
def test_invalid_sources_are_one_invalid_response_check_without_attempt_or_store(monkeypatch, name):
    ledger = Ledger(monkeypatch)
    with pytest.raises(FuelArchiveError):
        importing(http=INVALID_SOURCES[name](), clock=Clock(T1))
    assert ledger.events == [check(SourceCheckState.ERROR, T1, code="source.invalid_response")]


@pytest.mark.parametrize("cap", ["MAX_ZIP_BYTES", "MAX_XLSX_BYTES"])
def test_oversized_archives_and_workbooks_are_invalid_responses(monkeypatch, cap):
    monkeypatch.setattr(erb_fuel, cap, 64)
    ledger = Ledger(monkeypatch)
    with pytest.raises(FuelArchiveError, match="larger than expected"):
        importing(clock=Clock(T1))
    assert ledger.events == [check(SourceCheckState.ERROR, T1, code="source.invalid_response")]


def test_an_oversized_number_cell_is_not_a_source_error(monkeypatch):
    ledger = Ledger(monkeypatch)
    result = importing(http=serving(zip_of({"x.xlsx": huge_integer_cell_xlsx()})), clock=Clock(T1, T2, T3))
    assert result["invalid_value_cells"] == 1
    assert ledger.events[0] == check(SourceCheckState.SUCCESS, T1, OCT)  # the other October products survive


def test_a_large_general_value_takes_the_normal_lifecycle(monkeypatch):
    ledger = Ledger(monkeypatch)
    october = (2026, "October", 1e26, 33.27, 29.76, 31.85, 33.27)
    xlsx = workbook(retail=[*ARCHIVE[:9], october], fmt="General")
    result = importing(date(2026, 10, 1), date(2026, 10, 31), http=serving(zip_of({"x.xlsx": xlsx})), clock=Clock(T1, T2, T3))
    assert (result["in_range"], result["invalid_value_cells"]) == (5, 0)
    assert ledger.events == [check(SourceCheckState.SUCCESS, T1, OCT), ("attempt", *PAIR, T2, 101),
                             ("save", [(2026, 10)], 5, URL, NOW), ("finish", 202, T3, IngestionOutcome.SUCCESS, None)]


def test_a_valid_unicode_member_name_takes_the_normal_lifecycle(monkeypatch):
    ledger = Ledger(monkeypatch)
    importing(http=serving(zip_of({"Prix_ÉRB_2026_ľ.xlsx": workbook(retail=ARCHIVE)})), clock=Clock(T1, T2, T3))
    assert ledger.names() == ["check", "attempt", "save", "finish"] and ledger.events[0][3].state is SourceCheckState.SUCCESS


# -------------------------------------------------------------------------------------------------------------- range errors
@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("start,end,message", [(date(2026, 3, 1), date(2026, 1, 1), "after"),
                                               (date(2026, 1, 1), date(2026, 12, 1), "future")])
def test_range_errors_fail_before_any_request_or_evidence(monkeypatch, dry_run, start, end, message):
    ledger = Ledger(monkeypatch)
    seen = []
    with pytest.raises(ValueError, match=message) as raised:
        importing(start, end, http=serving(seen=seen), clock=Clock(), dry_run=dry_run)
    assert not isinstance(raised.value, FuelArchiveError)
    assert seen == [] and ledger.events == []


def test_a_range_without_usable_rows_records_the_success_and_starts_no_attempt(monkeypatch):
    ledger = Ledger(monkeypatch)
    result = importing(date(2025, 1, 1), date(2025, 12, 31), clock=Clock(T1))
    assert (result["in_range"], result["valid_rows"], result["inserted"]) == (0, 50, 0)
    assert ledger.events == [check(SourceCheckState.SUCCESS, T1, OCT)]


# ----------------------------------------------------------------------------------------------------------- store outcomes
def test_a_repeat_import_is_a_successful_no_op(monkeypatch):
    ledger = Ledger(monkeypatch, save_result=(0, 15))
    result = importing(clock=Clock(T1, T2, T3))
    assert (result["inserted"], result["already_present"]) == (0, 15)
    assert ledger.events[-1] == ("finish", 202, T3, IngestionOutcome.SUCCESS, None)


def test_a_conflict_is_a_store_conflict_and_the_original_propagates(monkeypatch):
    conflict = FuelConflictError(2)
    ledger = Ledger(monkeypatch, fail={"save": conflict})
    with pytest.raises(FuelConflictError) as raised:
        importing(clock=Clock(T1, T2, T3))
    assert raised.value is conflict
    assert ledger.names() == ["check", "attempt", "save", "finish"]
    assert ledger.events[-1] == ("finish", 202, T3, IngestionOutcome.ERROR, "store.conflict")


def test_any_other_store_failure_is_a_store_error_and_the_original_propagates(monkeypatch):
    boom = RuntimeError("postgresql://u:SECRET@h/db 31.46")
    ledger = Ledger(monkeypatch, fail={"save": boom})
    with pytest.raises(RuntimeError) as raised:
        importing(clock=Clock(T1, T2, T3))
    assert raised.value is boom
    assert ledger.events[-1] == ("finish", 202, T3, IngestionOutcome.ERROR, "store.error")
    assert "SECRET" not in repr(ledger.events) and "31.46" not in repr(ledger.events)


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
    conflict = FuelConflictError(1)
    Ledger(monkeypatch, fail={"save": conflict, "finish": RuntimeError("ledger down")})
    with pytest.raises(RuntimeError, match="ledger down") as raised:
        importing(clock=Clock(T1, T2, T3))
    assert raised.value.__context__ is conflict


def test_a_failed_source_error_record_propagates_chained_to_the_source_failure(monkeypatch):
    Ledger(monkeypatch, fail={"check": RuntimeError("ledger down")})
    with pytest.raises(RuntimeError, match="ledger down") as raised:
        importing(http=serving(b"garbage"), clock=Clock(T1))
    assert isinstance(raised.value.__context__, FuelArchiveError)


# ------------------------------------------------------------------------------------------------------------------ dry run
def test_a_dry_run_never_touches_postgresql_for_valid_sources(monkeypatch):
    forbid_database(monkeypatch)
    seen = []
    result = importing(http=serving(seen=seen), dry_run=True)
    assert len(seen) == 2  # it still lists media, downloads, validates and parses
    assert (result["in_range"], result["inserted"]) == (15, 0)


@pytest.mark.parametrize("http", [*INVALID_SOURCES.values(), lambda: serving(media=lambda r: httpx.Response(503))],
                         ids=[*INVALID_SOURCES, "media-503"])
def test_a_dry_run_of_a_bad_source_raises_without_any_database_access(monkeypatch, http):
    forbid_database(monkeypatch)
    with pytest.raises((FuelArchiveError, httpx.HTTPError)):
        importing(http=http(), dry_run=True)


# ------------------------------------------------------------------------------------------------------------- event clock
def test_without_a_clock_a_fixed_now_stamps_every_event(monkeypatch):
    ledger = Ledger(monkeypatch)
    importing()
    assert ledger.events[0][3] == SourceCheck(SourceCheckState.SUCCESS, NOW, OCT)
    assert ledger.events[1][3] == NOW and ledger.events[3][2] == NOW


def test_without_now_or_clock_the_system_utc_clock_is_read_at_each_event(monkeypatch):
    ledger = Ledger(monkeypatch)
    before = datetime.now(UTC)
    run(job.run_backfill(*JAN_TO_MAR, client=serving()))
    after = datetime.now(UTC)
    times = [ledger.events[0][3].checked_at, ledger.events[1][3], ledger.events[2][4], ledger.events[3][2]]
    assert all(t.tzinfo is not None and t.utcoffset().total_seconds() == 0 for t in times)
    assert before <= times[0] <= times[1] <= times[3] <= after and before <= times[2] <= after


def own_client(monkeypatch):
    """The client the job opens itself (client=None) talks to the synthetic ERB, never the network."""
    real = httpx.AsyncClient
    monkeypatch.setattr(job.httpx, "AsyncClient", lambda *a, **k: real(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json=LISTING) if "wp-json" in str(r.url) else httpx.Response(200, content=archive()))))


def test_the_clock_is_kept_when_the_job_opens_its_own_client(monkeypatch):
    ledger = Ledger(monkeypatch)
    own_client(monkeypatch)
    run(job.run_backfill(*JAN_TO_MAR, now=NOW, clock=Clock(T1, T2, T3)))  # no client: the job re-enters with its own
    assert [ledger.events[0][3].checked_at, ledger.events[1][3], ledger.events[3][2]] == [T1, T2, T3]


def test_every_database_call_runs_off_the_event_loop_thread(monkeypatch):
    ledger = Ledger(monkeypatch)
    loop_threads = []

    async def go():
        loop_threads.append(threading.get_ident())
        return await job.run_backfill(*JAN_TO_MAR, client=serving(), now=NOW)
    run(go())
    assert len(ledger.threads) == 4 and loop_threads[0] not in ledger.threads


# --------------------------------------------------------------------------------------------------------------------- CLI
def test_cli_output_is_unchanged_and_never_prints_ledger_state(monkeypatch, capsys):
    Ledger(monkeypatch)
    own_client(monkeypatch)
    assert job.main(["--from", "2026-01-01", "--to", "2026-03-31"]) == 0
    captured = capsys.readouterr()
    assert captured.out == ("records_examined=10 valid_rows=50 in_range=15 missing_cells=0 hidden_precision_cells=0 "
                            "invalid_value_cells=0 ambiguous_duplicate_cells=0 inserted=15 already_present=0 conflicts=0\n")
    assert captured.err == ""


def test_cli_stderr_for_a_recorded_source_failure_stays_safe(monkeypatch, capsys):
    ledger = Ledger(monkeypatch)
    real = httpx.AsyncClient
    monkeypatch.setattr(job.httpx, "AsyncClient", lambda *a, **k: real(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, content=b"{not json", headers={"content-type": "application/json"}))))
    assert job.main(["--from", "2026-01-01", "--to", "2026-03-31"]) == 1
    captured = capsys.readouterr()
    assert captured.err == "backfill failed: Unexpected media listing\n" and captured.out == ""
    assert ledger.names() == ["check"] and ledger.events[0][4] == "source.invalid_response"


# ------------------------------------------------------------------------------------------------------------------- scope
def test_keys_and_vocabulary_are_stable_constants():
    assert (job.OBSERVABILITY_DATASET_KEY, job.OBSERVABILITY_SOURCE_KEY) == PAIR
    assert (job.SOURCE_HTTP_ERROR, job.SOURCE_INVALID_RESPONSE, job.STORE_CONFLICT, job.STORE_ERROR) == (
        "source.http_error", "source.invalid_response", "store.conflict", "store.error")


def test_no_freshness_evaluation_and_the_adapter_and_build_ups_record_nothing():
    job_source = inspect.getsource(job)
    assert "evaluate_freshness" not in job_source and "FreshnessPolicy" not in job_source and "NO_PUBLICATION" not in job_source
    adapter = inspect.getsource(erb_fuel)
    assert "data_observability" not in adapter and "data_freshness" not in adapter
    from app.jobs import backfill_fuel_buildups
    assert "data_observability" not in inspect.getsource(backfill_fuel_buildups)
