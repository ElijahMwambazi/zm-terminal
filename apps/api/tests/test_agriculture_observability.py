"""Offline tests for the fifth observability producer: the manual Ministry of Agriculture market-bulletin importer
(backfill_agriculture), plus the adapter hardening it relies on (source-controlled JSON/URL/date/calendar failures surface as
AgricultureSourceError, never a raw built-in exception). SYNTHETIC media listings and real, locally generated PDFs through
httpx.MockTransport; the ledger and the Agriculture store are replaced by a recorder, so no database or network is used. The
real-PostgreSQL proof is in test_agriculture_observability_db.py."""

import asyncio
import inspect
import threading
from datetime import date, datetime, timezone
from decimal import Decimal

import httpx
import pytest

from app.jobs import backfill_agriculture as job
from app.services import agriculture_store, data_observability, moa_agriculture
from app.services.agriculture_store import AgricultureConflictError
from app.services.data_freshness import Observation, ObservationId, SourceCheck, SourceCheckState
from app.services.data_observability import IngestionOutcome
from app.services.moa_agriculture import AgricultureSourceError, UnsupportedLayoutError
from test_agriculture import LAYOUT_B, NOW

UTC = timezone.utc
PAIR = ("agriculture.maize_soya.monthly", "moa.market_bulletins")
JAN_2026 = Observation(ObservationId.month(2026, 1))
T1, T2, T3 = (datetime(2026, 11, 20, 10, 0, s, tzinfo=UTC) for s in (1, 2, 3))
APR_TO_JUN = (date(2025, 4, 1), date(2025, 6, 1))
DB_CALLS = ("record_source_check", "start_ingestion_attempt", "finish_ingestion_attempt", "save_agriculture_prices")
UPLOADS = "https://www.agriculture.gov.zm/wp-content/uploads"
MONTHS = moa_agriculture.MONTHS


# ------------------------------------------------------------------------------------------------------------ PDF fixtures
def pdf(lines: list[str]) -> bytes:
    """A real one-page PDF (Helvetica text, one line per row) that pdfplumber reads back line by line. No lines: a valid PDF with
    no text layer."""
    def esc(t):
        return t.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    ops = ["BT /F1 6 Tf 8 TL 20 820 Td", *(f"({esc(line)}) Tj T*" for line in lines), "ET"]
    stream = "\n".join(ops).encode("latin-1")
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 1200 842] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
               b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1) + b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(out)


def price(commodity: str, month: date) -> Decimal:
    """A deterministic, positive ZMW/kg value per commodity and month, so overlapping bulletins agree unless overridden."""
    base = 5 if commodity == "MAIZE" else 9
    return Decimal(f"{base + (month.year * 12 + month.month) % 4}.{(month.month * 7) % 100:02d}")


def layout_b(first_year: int, first_month: int, *, override: dict | None = None) -> str:
    """A Layout B bulletin text covering ten calendar months from (first_year, first_month); `override` maps
    (commodity, month) to a different printed value."""
    months = [date(first_year + (first_month - 1 + i) // 12, (first_month - 1 + i) % 12 + 1, 1) for i in range(10)]
    values = {c: [(override or {}).get((c, m), price(c, m)) for m in months] for c in ("MAIZE", "SOYA_BEANS")}

    def row(prices):
        tokens = [prices[0], prices[1]]
        for p in prices[2:]:
            tokens += ["1.00", p]
        return " ".join(str(t) for t in [*tokens, "2.00", "3.00"])
    last = months[-1]
    last_day = 31 if last.month in (1, 3, 5, 7, 8, 10, 12) else 29 if last.month == 2 else 30
    return f"""MINISTRY OF AGRICULTURE
DEPARTMENT OF AGRIBUSINESS AND MARKETING
Market Information Bulletin
Bulletin No: 0201 - 1st {MONTHS[months[0].month - 1].title()} {months[0].year} to {last_day} {MONTHS[last.month - 1].title()} {last.year}
Table 1: National Average Commodity Prices
COMMODITY {MONTHS[months[-2].month - 1]} {MONTHS[last.month - 1]} % CHANGE
ZMW/KG ZMW/KG
Maize {values['MAIZE'][-2]} {values['MAIZE'][-1]} 1.00
Sorghum 15.16 15.79 4.16
Soya Beans {values['SOYA_BEANS'][-2]} {values['SOYA_BEANS'][-1]} 1.00
Mixed Beans 33.05 35.98 8.87
Graph 1
Table 3: Percentage Change in Commodity Prices
All prices are in ZMW. Percentage change columns show the percentage change associated with the corresponding month.
Commodity {' '.join(m.strftime('%B') for m in months)} Overall percent change
Maize (Kg) {row(values['MAIZE'])}
Sorghum(Kg) 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20
Soya Beans (Kg) {row(values['SOYA_BEANS'])}
Mixed Beans (Kg) 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20
"""


OLD_ZMK = "NATIONAL COMMODITY AVERAGE PRICES\nZMK/MT ZMK/Kg\nMaize 8371.98 8.37"
OLD_URL = f"{UPLOADS}/2024/05/Market-Bulletin-May-2024.pdf"
MAR_URL = f"{UPLOADS}/2026/02/March-2025-to-December-2025-Market-Bulletin.pdf"
APR_URL = f"{UPLOADS}/2026/05/April-2025-to-January-2026-final.docx.pdf"
NEW_URL = f"{UPLOADS}/2026/06/Market-Bulletin-New-Format.pdf"
SAME_URL = f"{UPLOADS}/2026/05/Market-Bulletin-Annex.pdf"


def bulletin(url, when, text, *, title="Market Information Bulletin"):
    return {"url": url, "date": when, "title": title, "text": text}


OLD = bulletin(OLD_URL, "2024-05-16T09:00:00", OLD_ZMK)
MAR = bulletin(MAR_URL, "2026-02-10T08:30:00", layout_b(2025, 3))  # Mar-Dec 2025, agrees with APR on the overlap
APR = bulletin(APR_URL, "2026-05-21T10:00:00", layout_b(2025, 4))  # Apr 2025-Jan 2026: the newest supported bulletin
NEWER_UNSUPPORTED = bulletin(NEW_URL, "2026-06-15T11:00:00", "MARKET BULLETIN\nA redesigned layout this importer has never seen")
SAME_DATE_UNSUPPORTED = bulletin(SAME_URL, "2026-05-21T15:00:00", OLD_ZMK)
COLLECTION = [OLD, MAR, APR]  # documents 3: supported 2, unsupported 1 (older); 11 months x 2 commodities = 22 unique rows


def item(b):
    return {"source_url": b["url"], "mime_type": "application/pdf", "title": {"rendered": b["title"]}, "date": b["date"]}


def serving(collection=COLLECTION, *, listing=None, listing_body=None, media=None, download=None, seen=None):
    """The Ministry WordPress media API (both searches return the same listing) plus the PDF downloads. `media`/`download`
    override a response (a callable may raise)."""
    documents = {b["url"]: pdf(b["text"].splitlines()) for b in collection}

    def handler(request):
        if seen is not None:
            seen.append(str(request.url.copy_with(query=None)))
        if "wp-json" in str(request.url):
            if media:
                return media(request)
            if listing_body is not None:
                return httpx.Response(200, content=listing_body, headers={"content-type": "application/json"})
            return httpx.Response(200, json=[item(b) for b in collection] if listing is None else listing)
        if download:
            return download(request)
        return httpx.Response(200, content=documents[str(request.url)], headers={"content-type": "application/pdf"})
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def run(coro):
    return asyncio.run(coro)


class Clock:
    def __init__(self, *instants):
        self.instants = list(instants)

    def __call__(self):
        assert self.instants, "the event clock was read more often than expected"
        return self.instants.pop(0)


class Ledger:
    """Stands in for the ledger and the Agriculture store; records every call in order. `fail` maps an event to an exception."""

    def __init__(self, monkeypatch, *, save_result=(6, 0), fail=None):
        self.events, self.fail, self.save_result, self.threads, self.saved = [], dict(fail or {}), save_result, [], []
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

    def save_agriculture_prices(self, rows, *, engine=None):
        self.saved = list(rows)
        self._note(("save", sorted({(r.period_start.year, r.period_start.month) for r in rows}), len(rows)), "save")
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
    monkeypatch.setattr(agriculture_store, "get_engine", lambda: pytest.fail("dry run must not reach PostgreSQL"))


def importing(start=APR_TO_JUN[0], end=APR_TO_JUN[1], *, http=None, clock=None, dry_run=False, now=NOW):
    return run(job.run_backfill(start, end, dry_run=dry_run, client=http or serving(), now=now, clock=clock))


def check(state, at, observation=None, code=None):
    return ("check", *PAIR, SourceCheck(state, at, observation), code)


def discover(**kwargs):
    return run(moa_agriculture.discover_bulletins(serving(**kwargs)))


def parse(text, publication_date=date(2026, 5, 21)):
    return moa_agriculture.parse_layout_b_text(text, publication_date=publication_date, source_url=APR_URL, retrieved_at=NOW)


# ------------------------------------------------------------- adapter hardening (source-controlled -> AgricultureSourceError)
@pytest.mark.parametrize("body", [b"{not json", b'["\xff\xfe"]', b"[" * 200000 + b"]" * 200000], ids=["malformed", "utf8", "nesting"])
def test_undecodable_media_json_is_a_bounded_source_error(body):
    with pytest.raises(AgricultureSourceError, match="^Ministry media API returned invalid JSON$") as raised:
        discover(listing_body=body)
    assert type(raised.value) is AgricultureSourceError and str(body[:10]) not in str(raised.value)


@pytest.mark.parametrize("url", ["https://[", "https://user@[", "//[", "https://[zz]/wp-content/uploads/market.pdf"])
def test_a_malformed_media_url_is_never_an_official_pdf(url):
    assert moa_agriculture._official_pdf(url) is False
    listing = [{"source_url": url, "mime_type": "application/pdf", "title": {"rendered": "Market"}, "date": APR["date"]}]
    assert discover(listing=listing) == []  # ignored like any non-Ministry URL, never a raw ValueError
    assert [b.source_url for b in discover(listing=[*listing, item(APR)])] == [APR_URL]


@pytest.mark.parametrize("url", [APR_URL.replace("https:", "http:"), APR_URL.replace("www.agriculture.gov.zm", "evil.example"),
                                 "https://www.agriculture.gov.zm/files/market.pdf", APR_URL[:-4] + ".docx"])
def test_the_official_pdf_check_stays_strict(url):
    assert moa_agriculture._official_pdf(APR_URL) and moa_agriculture._official_pdf(APR_URL.replace("www.", ""))
    assert moa_agriculture._official_pdf(url) is False


@pytest.mark.parametrize("bad", [None, 20260521, "", "2026-05-21", "20260521", "2026-W21-3", "2026-05-21junk",
                                 "2026-05-21 garbage", "2026-05-21T10:00:00Z", "2026-13-01T10:00:00", "2026-02-30T10:00:00",
                                 "0000-01-01T00:00:00", "2026-05-21T25:00:00"])
def test_a_malformed_media_date_fails_closed_instead_of_reordering_publications(bad):
    with pytest.raises(AgricultureSourceError) as raised:
        moa_agriculture._publication_date(bad)
    assert type(raised.value) is AgricultureSourceError
    with pytest.raises(AgricultureSourceError):  # on a relevant item it fails the whole discovery
        discover(listing=[item(APR), {**item(MAR), "date": bad}])


def test_a_wordpress_media_date_yields_only_its_calendar_date():
    assert moa_agriculture._publication_date("2026-05-21T23:59:59") == date(2026, 5, 21)
    assert [b.publication_date for b in discover()] == [date(2024, 5, 16), date(2026, 2, 10), date(2026, 5, 21)]


@pytest.mark.parametrize("first,last", [("31st February 2025", "31st January 2026"), ("00 April 2025", "31st January 2026"),
                                        ("30th April 0000", "31st January 2026"), ("30th April 2025", "32nd January 2026"),
                                        ("30th April 2025", "29 February 2026")])
def test_an_invalid_calendar_period_is_a_bounded_source_error(first, last):
    text = LAYOUT_B.replace("30th April 2025", first).replace("31st January 2026", last)
    with pytest.raises(AgricultureSourceError, match="^Bulletin reporting period is not a valid calendar date$") as raised:
        parse(text)
    assert type(raised.value) is AgricultureSourceError


def test_a_valid_period_still_parses_and_an_inverted_one_still_fails():
    assert len(parse(LAYOUT_B)) == 20
    with pytest.raises(AgricultureSourceError, match="inverted"):
        parse(LAYOUT_B.replace("30th April 2025", "30th April 2027"))


def test_a_huge_grammar_valid_number_stays_an_exact_decimal():
    huge = "9" * 400 + "." + "1" * 50
    rows = parse(LAYOUT_B.replace("Maize (Kg) 8.81", f"Maize (Kg) {huge}"))
    assert rows[0].source_price == Decimal(huge) and type(rows[0].source_price) is Decimal


@pytest.mark.parametrize("data", [b"%PDF-1.4 garbage", b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>", pdf([])],
                         ids=["garbage", "truncated", "no-text-layer"])
def test_malformed_pdfs_stay_bounded(data):
    with pytest.raises(AgricultureSourceError) as raised:
        moa_agriculture.extract_pdf_text(data)
    assert type(raised.value) is AgricultureSourceError


def test_a_generated_pdf_round_trips_through_pdfplumber():
    rows = moa_agriculture.parse_pdf(pdf(LAYOUT_B.strip().splitlines()), publication_date=date(2026, 5, 21),
                                     source_url=APR_URL, retrieved_at=NOW)
    assert rows == parse(LAYOUT_B)


# ----------------------------------------------------------------------------------------------------- collection lifecycle
def test_the_normal_collection_records_a_month_success_then_the_ingestion_lifecycle(monkeypatch):
    ledger = Ledger(monkeypatch)
    result = importing(clock=Clock(T1, T2, T3))
    assert result == {"documents_discovered": 3, "documents_supported": 2, "documents_unsupported": 1, "observations_parsed": 22,
                      "in_range": 6, "maize_observations": 3, "soya_observations": 3, "inserted": 6, "already_present": 0,
                      "conflicts": 0}
    assert ledger.events == [check(SourceCheckState.SUCCESS, T1, JAN_2026), ("attempt", *PAIR, T2, 101),
                             ("save", [(2025, 4), (2025, 5), (2025, 6)], 6),
                             ("finish", 202, T3, IngestionOutcome.SUCCESS, None)]
    assert ledger.events[0][3].latest_observation.published_at is None
    assert {r.retrieved_at for r in ledger.saved} == {NOW}
    assert {(r.period_start, r.publication_date, r.publication_date_source) for r in ledger.saved if r.commodity == "MAIZE"} == {
        (date(2025, m, 1), date(2026, 5, 21), "media_upload") for m in (4, 5, 6)}  # date-level provenance kept on the rows


def test_the_source_latest_is_collection_wide_and_the_range_narrows_only_storage(monkeypatch):
    ledger = Ledger(monkeypatch)
    importing(date(2025, 3, 1), date(2025, 3, 1), clock=Clock(T1, T2, T3))
    assert ledger.events[0] == check(SourceCheckState.SUCCESS, T1, JAN_2026)  # not 2025-03, not the --to month
    assert ledger.events[2] == ("save", [(2025, 3)], 2)  # March appears only in the older supported bulletin


def test_success_is_recorded_only_after_every_bulletin_was_downloaded_and_parsed(monkeypatch):
    ledger = Ledger(monkeypatch)
    seen = []
    real = moa_agriculture.parse_pdf

    def parse_spy(*a, **k):
        assert ledger.events == [], "no evidence before the whole collection is parsed"
        return real(*a, **k)
    monkeypatch.setattr(moa_agriculture, "parse_pdf", parse_spy)
    importing(http=serving(seen=seen), clock=Clock(T1, T2, T3))
    assert sorted(u for u in seen if "wp-json" not in u) == sorted([OLD_URL, MAR_URL, APR_URL])
    assert len([u for u in seen if "wp-json" in u]) == 2  # both searches


def test_an_identical_repeat_across_publications_collapses(monkeypatch):
    Ledger(monkeypatch)
    alone = importing(http=serving([APR]), clock=Clock(T1, T2, T3))
    Ledger(monkeypatch)
    with_overlap = importing(http=serving([MAR, APR]), clock=Clock(T1, T2, T3))
    assert (alone["observations_parsed"], with_overlap["observations_parsed"]) == (20, 22)


def test_conflicting_publications_are_an_invalid_response_without_attempt_or_store(monkeypatch):
    conflicting = bulletin(MAR_URL, MAR["date"], layout_b(2025, 3, override={("MAIZE", date(2025, 6, 1)): Decimal("99.99")}))
    ledger = Ledger(monkeypatch)
    with pytest.raises(AgricultureSourceError, match="Conflicting Ministry publications") as raised:
        importing(http=serving([conflicting, APR]), clock=Clock(T1))
    assert not isinstance(raised.value, UnsupportedLayoutError)
    assert ledger.events == [check(SourceCheckState.ERROR, T1, code="source.invalid_response")]
    assert "99.99" not in repr(ledger.events)


# ------------------------------------------------------------------------------------------------------ source evolution
def test_an_older_unsupported_layout_is_historical_coverage_not_a_source_error(monkeypatch):
    ledger = Ledger(monkeypatch)
    result = importing(http=serving([OLD, APR]), clock=Clock(T1, T2, T3))
    assert (result["documents_supported"], result["documents_unsupported"]) == (1, 1)
    assert ledger.events[0] == check(SourceCheckState.SUCCESS, T1, JAN_2026) and ledger.names()[-1] == "finish"


UNSUPPORTED_SOURCES = {
    "newer-unsupported": lambda: serving([OLD, MAR, APR, NEWER_UNSUPPORTED]),
    "same-date-unsupported": lambda: serving([MAR, APR, SAME_DATE_UNSUPPORTED]),
    "all-unsupported": lambda: serving([OLD, NEWER_UNSUPPORTED]),
    "only-unsupported": lambda: serving([OLD]),
}


@pytest.mark.parametrize("name", list(UNSUPPORTED_SOURCES))
def test_unsupported_content_at_the_current_vintage_fails_closed(monkeypatch, name):
    ledger = Ledger(monkeypatch)
    with pytest.raises(UnsupportedLayoutError):
        importing(http=UNSUPPORTED_SOURCES[name](), clock=Clock(T1))
    assert ledger.events == [check(SourceCheckState.ERROR, T1, code="source.unsupported_layout")]  # latest NULL, no attempt


def test_a_newer_unsupported_bulletin_does_not_let_the_old_month_look_current(monkeypatch):
    ledger = Ledger(monkeypatch)
    importing(clock=Clock(T1, T2, T3))
    assert ledger.events[0][3].latest_observation == JAN_2026
    ledger = Ledger(monkeypatch)
    with pytest.raises(UnsupportedLayoutError, match="current Ministry bulletin"):
        importing(http=serving([*COLLECTION, NEWER_UNSUPPORTED]), clock=Clock(T2))
    assert ledger.events == [check(SourceCheckState.ERROR, T2, code="source.unsupported_layout")]
    assert ledger.events[0][3].latest_observation is None


# ---------------------------------------------------------------------------------------------------------- source errors
def connect_error(request):
    raise httpx.ConnectError("refused", request=request)


def timeout(request):
    raise httpx.ReadTimeout("slow", request=request)


HTTP_FAILURES = {
    "media-503": lambda: serving(media=lambda r: httpx.Response(503, text="upstream body")),
    "media-transport": lambda: serving(media=connect_error),
    "bulletin-404": lambda: serving(download=lambda r: httpx.Response(404)),
    "bulletin-500": lambda: serving(download=lambda r: httpx.Response(500)),
    "bulletin-timeout": lambda: serving(download=timeout),
}


@pytest.mark.parametrize("name", list(HTTP_FAILURES))
def test_http_failures_are_one_http_error_check_without_attempt_or_store(monkeypatch, name):
    ledger = Ledger(monkeypatch)
    with pytest.raises(httpx.HTTPError):
        importing(http=HTTP_FAILURES[name](), clock=Clock(T1))
    assert ledger.events == [check(SourceCheckState.ERROR, T1, code="source.http_error")]


def pdf_response(body, ctype="application/pdf"):
    return lambda r: httpx.Response(200, content=body, headers={"content-type": ctype})


def with_text(text):
    return lambda: serving([OLD, bulletin(APR_URL, APR["date"], text)])


MALFORMED_URL_ONLY = [{"source_url": "https://user@[", "mime_type": "application/pdf", "title": {"rendered": "Market"},
                       "date": APR["date"]}]
INVALID_SOURCES = {
    "malformed-json": lambda: serving(listing_body=b"{not json"),
    "invalid-unicode-json": lambda: serving(listing_body=b'["\xff\xfe"]'),
    "nested-json": lambda: serving(listing_body=b"[" * 200000 + b"]" * 200000),
    "listing-not-a-list": lambda: serving(listing={"a": 1}),
    "invalid-media-item": lambda: serving(listing=[item(APR), "not-an-object"]),
    "malformed-url-only": lambda: serving(listing=MALFORMED_URL_ONLY),
    "invalid-publication-date": lambda: serving(listing=[item(APR), {**item(MAR), "date": "2026-W06-2"}]),
    "empty-collection": lambda: serving(listing=[]),
    "irrelevant-only": lambda: serving(listing=[{**item(APR), "source_url": f"{UPLOADS}/2026/05/Fertiliser-Notice.pdf",
                                                 "title": {"rendered": "Fertiliser notice"}}]),
    "wrong-content-type": lambda: serving(download=pdf_response(pdf(LAYOUT_B.splitlines()), "text/html")),
    "empty-pdf": lambda: serving(download=pdf_response(b"")),
    "non-pdf-bytes": lambda: serving(download=pdf_response(b"<html>not a pdf</html>")),
    "malformed-pdf": lambda: serving(download=pdf_response(b"%PDF-1.4 garbage")),
    "no-text-layer": lambda: serving(download=pdf_response(pdf([]))),
    "invalid-calendar-period": with_text(LAYOUT_B.replace("30th April 2025", "31st February 2025")),
    "structural-layout-b": with_text(LAYOUT_B.replace("Maize 5.99 7.00 16.85", "Maize 5.99 7.01 16.85")),
    "missing-currency": with_text(LAYOUT_B.replace("All prices are in ZMW.", "")),
}


@pytest.mark.parametrize("name", list(INVALID_SOURCES))
def test_invalid_sources_are_one_invalid_response_check_without_attempt_or_store(monkeypatch, name):
    ledger = Ledger(monkeypatch)
    with pytest.raises(AgricultureSourceError) as raised:
        importing(http=INVALID_SOURCES[name](), clock=Clock(T1))
    assert not isinstance(raised.value, UnsupportedLayoutError)
    assert ledger.events == [check(SourceCheckState.ERROR, T1, code="source.invalid_response")]


def test_an_oversized_pdf_is_an_invalid_response(monkeypatch):
    monkeypatch.setattr(moa_agriculture, "MAX_PDF_BYTES", 64)
    ledger = Ledger(monkeypatch)
    with pytest.raises(AgricultureSourceError, match="empty, oversized or invalid"):
        importing(clock=Clock(T1))
    assert ledger.events == [check(SourceCheckState.ERROR, T1, code="source.invalid_response")]


def test_a_malformed_irrelevant_url_beside_the_collection_is_ignored(monkeypatch):
    ledger = Ledger(monkeypatch)
    result = importing(http=serving(listing=[*MALFORMED_URL_ONLY, *(item(b) for b in COLLECTION)]), clock=Clock(T1, T2, T3))
    assert result["documents_discovered"] == 3 and ledger.events[0] == check(SourceCheckState.SUCCESS, T1, JAN_2026)


# ----------------------------------------------------------------------------------------------------------- range errors
@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("start,end,message", [(date(2025, 6, 1), date(2025, 4, 1), "after"),
                                               (date(2026, 1, 1), date(2026, 12, 1), "future")])
def test_range_errors_fail_before_any_request_or_evidence(monkeypatch, dry_run, start, end, message):
    ledger = Ledger(monkeypatch)
    seen = []
    with pytest.raises(ValueError, match=message) as raised:
        importing(start, end, http=serving(seen=seen), clock=Clock(), dry_run=dry_run)
    assert not isinstance(raised.value, AgricultureSourceError)
    assert seen == [] and ledger.events == []


def test_a_range_without_usable_rows_records_the_success_and_starts_no_attempt(monkeypatch):
    ledger = Ledger(monkeypatch)
    result = importing(date(2024, 1, 1), date(2024, 12, 1), clock=Clock(T1))
    assert (result["in_range"], result["observations_parsed"], result["inserted"]) == (0, 22, 0)
    assert ledger.events == [check(SourceCheckState.SUCCESS, T1, JAN_2026)]


# ---------------------------------------------------------------------------------------------------------- store outcomes
def test_a_repeat_import_is_a_successful_no_op(monkeypatch):
    ledger = Ledger(monkeypatch, save_result=(0, 6))
    result = importing(clock=Clock(T1, T2, T3))
    assert (result["inserted"], result["already_present"]) == (0, 6)
    assert ledger.events[-1] == ("finish", 202, T3, IngestionOutcome.SUCCESS, None)


def test_a_conflict_is_a_store_conflict_and_the_original_propagates(monkeypatch):
    conflict = AgricultureConflictError(2)
    ledger = Ledger(monkeypatch, fail={"save": conflict})
    with pytest.raises(AgricultureConflictError) as raised:
        importing(clock=Clock(T1, T2, T3))
    assert raised.value is conflict
    assert ledger.names() == ["check", "attempt", "save", "finish"]
    assert ledger.events[-1] == ("finish", 202, T3, IngestionOutcome.ERROR, "store.conflict")


def test_any_other_store_failure_is_a_store_error_and_the_original_propagates(monkeypatch):
    boom = RuntimeError("postgresql://u:SECRET@h/db 7.00")
    ledger = Ledger(monkeypatch, fail={"save": boom})
    with pytest.raises(RuntimeError) as raised:
        importing(clock=Clock(T1, T2, T3))
    assert raised.value is boom
    assert ledger.events[-1] == ("finish", 202, T3, IngestionOutcome.ERROR, "store.error")
    assert "SECRET" not in repr(ledger.events) and "7.00" not in repr(ledger.events)


# --------------------------------------------------------------------------------------------------------- ledger failures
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
    conflict = AgricultureConflictError(1)
    Ledger(monkeypatch, fail={"save": conflict, "finish": RuntimeError("ledger down")})
    with pytest.raises(RuntimeError, match="ledger down") as raised:
        importing(clock=Clock(T1, T2, T3))
    assert raised.value.__context__ is conflict


@pytest.mark.parametrize("http,expected", [(INVALID_SOURCES["malformed-pdf"], AgricultureSourceError),
                                           (UNSUPPORTED_SOURCES["newer-unsupported"], UnsupportedLayoutError),
                                           (HTTP_FAILURES["media-503"], httpx.HTTPStatusError)],
                         ids=["invalid", "unsupported", "http"])
def test_a_failed_source_error_record_propagates_chained_to_the_source_failure(monkeypatch, http, expected):
    Ledger(monkeypatch, fail={"check": RuntimeError("ledger down")})
    with pytest.raises(RuntimeError, match="ledger down") as raised:
        importing(http=http(), clock=Clock(T1))
    assert isinstance(raised.value.__context__, expected)


# ---------------------------------------------------------------------------------------------------------------- dry run
def test_a_dry_run_never_touches_postgresql_for_valid_sources(monkeypatch):
    forbid_database(monkeypatch)
    seen = []
    result = importing(http=serving(seen=seen), dry_run=True)
    assert len(seen) == 5  # both searches and every bulletin: it still discovers, downloads, classifies and parses
    assert (result["in_range"], result["documents_unsupported"], result["inserted"]) == (6, 1, 0)


@pytest.mark.parametrize("http", [*INVALID_SOURCES.values(), *UNSUPPORTED_SOURCES.values(), *HTTP_FAILURES.values()],
                         ids=[*INVALID_SOURCES, *UNSUPPORTED_SOURCES, *HTTP_FAILURES])
def test_a_dry_run_of_a_bad_source_raises_without_any_database_access(monkeypatch, http):
    forbid_database(monkeypatch)
    with pytest.raises((AgricultureSourceError, httpx.HTTPError)):
        importing(http=http(), dry_run=True)


# ------------------------------------------------------------------------------------------------------------ event clock
def test_without_a_clock_a_fixed_now_stamps_every_event(monkeypatch):
    ledger = Ledger(monkeypatch)
    importing()
    assert ledger.events[0][3] == SourceCheck(SourceCheckState.SUCCESS, NOW, JAN_2026)
    assert ledger.events[1][3] == NOW and ledger.events[3][2] == NOW


def test_without_now_or_clock_the_system_utc_clock_is_read_at_each_event(monkeypatch):
    ledger = Ledger(monkeypatch)
    before = datetime.now(UTC)
    run(job.run_backfill(*APR_TO_JUN, client=serving()))
    after = datetime.now(UTC)
    times = [ledger.events[0][3].checked_at, ledger.events[1][3], ledger.events[3][2]]
    assert all(t.tzinfo is not None and t.utcoffset().total_seconds() == 0 for t in times)
    assert before <= times[0] <= times[1] <= times[2] <= after
    assert all(before <= r.retrieved_at <= after for r in ledger.saved)


def own_client(monkeypatch, collection=COLLECTION):
    """The client the job opens itself (client=None) talks to the synthetic Ministry, never the network."""
    real = httpx.AsyncClient
    documents = {b["url"]: pdf(b["text"].splitlines()) for b in collection}

    def handler(r):
        if "wp-json" in str(r.url):
            return httpx.Response(200, json=[item(b) for b in collection])
        return httpx.Response(200, content=documents[str(r.url)], headers={"content-type": "application/pdf"})
    monkeypatch.setattr(job.httpx, "AsyncClient", lambda *a, **k: real(transport=httpx.MockTransport(handler)))


def test_the_clock_is_kept_when_the_job_opens_its_own_client(monkeypatch):
    ledger = Ledger(monkeypatch)
    own_client(monkeypatch)
    run(job.run_backfill(*APR_TO_JUN, now=NOW, clock=Clock(T1, T2, T3)))  # no client: the job re-enters with its own
    assert [ledger.events[0][3].checked_at, ledger.events[1][3], ledger.events[3][2]] == [T1, T2, T3]


def test_every_database_call_runs_off_the_event_loop_thread(monkeypatch):
    ledger = Ledger(monkeypatch)
    loop_threads = []

    async def go():
        loop_threads.append(threading.get_ident())
        return await job.run_backfill(*APR_TO_JUN, client=serving(), now=NOW)
    run(go())
    assert len(ledger.threads) == 4 and loop_threads[0] not in ledger.threads


# -------------------------------------------------------------------------------------------------------------------- CLI
def test_cli_output_is_unchanged_and_never_prints_ledger_state(monkeypatch, capsys):
    Ledger(monkeypatch)
    own_client(monkeypatch)
    assert job.main(["--from", "2025-04", "--to", "2025-06"]) == 0
    captured = capsys.readouterr()
    assert captured.out == ("documents_discovered=3 documents_supported=2 documents_unsupported=1 observations_parsed=22 "
                            "in_range=6 maize_observations=3 soya_observations=3 inserted=6 already_present=0 conflicts=0\n")
    assert captured.err == ""


def test_cli_stderr_for_a_recorded_source_failure_stays_safe(monkeypatch, capsys):
    ledger = Ledger(monkeypatch)
    own_client(monkeypatch, [*COLLECTION, NEWER_UNSUPPORTED])
    assert job.main(["--from", "2025-04", "--to", "2025-06"]) == 1
    captured = capsys.readouterr()
    assert captured.err == "backfill failed: The current Ministry bulletin uses an unsupported layout\n" and captured.out == ""
    assert ledger.names() == ["check"] and ledger.events[0][4] == "source.unsupported_layout"


def test_cli_stderr_for_malformed_media_json_is_bounded(monkeypatch, capsys):
    Ledger(monkeypatch)
    real = httpx.AsyncClient
    monkeypatch.setattr(job.httpx, "AsyncClient", lambda *a, **k: real(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, content=b"{not json", headers={"content-type": "application/json"}))))
    assert job.main(["--from", "2025-04", "--to", "2025-06"]) == 1
    assert capsys.readouterr().err == "backfill failed: Ministry media API returned invalid JSON\n"


# ------------------------------------------------------------------------------------------------------------------ scope
def test_keys_and_vocabulary_are_stable_constants():
    assert (job.OBSERVABILITY_DATASET_KEY, job.OBSERVABILITY_SOURCE_KEY) == PAIR
    assert (job.SOURCE_HTTP_ERROR, job.SOURCE_INVALID_RESPONSE, job.SOURCE_UNSUPPORTED_LAYOUT, job.STORE_CONFLICT,
            job.STORE_ERROR) == ("source.http_error", "source.invalid_response", "source.unsupported_layout", "store.conflict",
                                 "store.error")
    for code in ("source.http_error", "source.invalid_response", "source.unsupported_layout", "store.conflict", "store.error"):
        assert data_observability.validate_error_code(code) == code  # the existing grammar; no ledger change needed


def test_no_freshness_evaluation_and_the_adapter_records_nothing():
    job_source = inspect.getsource(job)
    assert "evaluate_freshness" not in job_source and "FreshnessPolicy" not in job_source and "NO_PUBLICATION" not in job_source
    adapter = inspect.getsource(moa_agriculture)
    assert "data_observability" not in adapter and "data_freshness" not in adapter
    assert "data_observability" not in inspect.getsource(agriculture_store)
