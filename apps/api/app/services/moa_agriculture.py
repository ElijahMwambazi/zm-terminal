"""Strict Ministry of Agriculture market-bulletin ingestion (Layout B only).

The first supported source family is the April 2025-January 2026 style bulletin:
Table 3 contains one national ZMW/kg monthly series and Table 1 repeats the
last two months. Printed percentage-change columns are deliberately ignored.
Older ZMK/MT + ZMK/Kg layouts are recognised as unsupported, not repaired.

Source-controlled malformations surface as AgricultureSourceError (never a raw JSONDecodeError, UnicodeDecodeError,
RecursionError, JSON integer-limit or calendar ValueError); a URL that cannot be parsed, or whose authority is not exactly an
official Ministry host, is simply not an official Ministry URL. Discovery reads every page of both media searches and
validates the WordPress pagination metadata; redirects are never followed.
"""

import io
import re
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from html import unescape
from urllib.parse import unquote, urlparse

import httpx

from app.config import get_settings

MOA_SOURCE = "Ministry of Agriculture, Department of Agribusiness and Marketing"
MOA_INDEX_URL = "https://www.agriculture.gov.zm/monthly-market-information-bullet/"
ALLOWED_HOSTS = {"www.agriculture.gov.zm", "agriculture.gov.zm"}
MAX_PDF_BYTES = 8 * 1024 * 1024
SEARCH_TERMS = ("market bulletin", "market")
MEDIA_PAGE_SIZE = 100  # the WordPress REST maximum
MAX_MEDIA_PAGES = 20  # a bounded crawl: a listing claiming more pages than this is refused, never truncated
USER_AGENT = {"User-Agent": "ZM-Terminal/0.1 (Ministry of Agriculture market bulletin importer)"}
MONTHS = (
    "JANUARY", "FEBRUARY", "MARCH", "APRIL", "MAY", "JUNE",
    "JULY", "AUGUST", "SEPTEMBER", "OCTOBER", "NOVEMBER", "DECEMBER",
)
PRICE_POSITIONS = (0, 1, 3, 5, 7, 9, 11, 13, 15, 17)


class AgricultureSourceError(ValueError):
    pass


class UnsupportedLayoutError(AgricultureSourceError):
    pass


@dataclass(frozen=True)
class Bulletin:
    source_url: str
    publication_date: date
    title: str


@dataclass(frozen=True)
class AgricultureRow:
    commodity: str
    period_start: date
    period_end: date
    publication_date: date
    publication_date_source: str
    source_price: Decimal
    normalized_zmw_per_kg: Decimal
    source_period_label: str
    source_url: str
    retrieved_at: datetime
    market_type: str = "national_average"
    provider: str = "moa"
    grade: str | None = None
    variety: str | None = None
    location_scope: str = "national"
    location: str | None = None
    price_basis: str = "indicative_average"
    source_currency: str = "ZMW"
    source_unit: str = "kg"
    source: str = MOA_SOURCE


def _official_authority(url: object) -> bool:
    """https and an authority that is exactly an official Ministry host: no userinfo, no port (not even :443), no other host.
    urlparse() and .hostname raise ValueError for malformed hosts (`https://[`): such a URL is not official. This classifies
    where a URL points; whether it can be safely fetched is a separate question (_fetchable)."""
    if not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url)
        host = parsed.hostname
    except ValueError:
        return False
    return parsed.scheme == "https" and parsed.netloc.lower() in ALLOWED_HOSTS and host in ALLOWED_HOSTS


# RFC 3986 characters only, every "%" starting a valid escape. Anything else (controls, DEL, space, C1, non-ASCII, a lone
# surrogate, a bare "%") is a source-controlled URL the importer will not send or reinterpret: it is never repaired.
_URL_SYNTAX = re.compile(r"(?:[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=]|%[0-9A-Fa-f]{2})*")


def _fetchable(url: str) -> bool:
    """Strict RFC 3986 syntax, and httpx, the parser that fetches the URL, must accept it and agree on the official
    authority. A JSON-decoded control character (`\\u0000`) raises httpx.InvalidURL and a lone surrogate (`\\ud800`)
    UnicodeEncodeError there; the syntax check rejects them (and other unsafe characters httpx would silently encode) first."""
    if not _URL_SYNTAX.fullmatch(url):
        return False
    try:
        fetched = httpx.URL(url)
    except (httpx.InvalidURL, UnicodeEncodeError):
        return False
    return fetched.scheme == "https" and fetched.host in ALLOWED_HOSTS and fetched.port is None and not fetched.userinfo


def _in_upload_scope(path: str) -> bool:
    path = path.lower()
    return path.startswith("/wp-content/uploads/") and path.endswith(".pdf")


# How discovery and fetch_pdf classify a source URL (the path is never inspected before authority and safety are settled).
FOREIGN, UNSAFE, OUT_OF_SCOPE, UPLOAD_PDF = "foreign", "unsafe", "out_of_scope", "upload_pdf"


def _classify_url(url: object) -> str:
    """FOREIGN: not an exact official Ministry authority. UNSAFE: official authority, but the URL cannot be fetched safely, or
    its literal path and the path httpx would actually request (escapes decoded, dot segments removed) disagree about the
    upload-PDF scope. OUT_OF_SCOPE: safe, and both views agree it is not an upload PDF. UPLOAD_PDF: safe, and both agree it is."""
    if not _official_authority(url):
        return FOREIGN
    if not _fetchable(url):
        return UNSAFE
    literal, requested = _in_upload_scope(urlparse(url).path), _in_upload_scope(httpx.URL(url).path)
    if literal != requested:
        return UNSAFE
    return UPLOAD_PDF if literal else OUT_OF_SCOPE


def _official_url(url: object) -> bool:
    """An official authority that can also be fetched safely: the only URLs ever requested."""
    return _official_authority(url) and _fetchable(url)


def _official_pdf(url: object) -> bool:
    return _classify_url(url) == UPLOAD_PDF


# WordPress REST `date`: local site time, "YYYY-MM-DDTHH:MM:SS". Only the calendar date is claimed (never an instant), but the
# whole value must have this shape: a prefix-only read would accept ISO week dates ("2026-W21-3"), basic dates ("20260521")
# or trailing junk and could misorder publications.
_MEDIA_DATE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")


def _media_datetime(value: object) -> datetime:
    """The validated upload timestamp (naive site-local time): used only to compare duplicate entries and to order uploads."""
    if not isinstance(value, str):
        raise AgricultureSourceError("Ministry media item has no publication date")
    if not _MEDIA_DATE.fullmatch(value):
        raise AgricultureSourceError("Ministry media publication date is invalid")
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise AgricultureSourceError("Ministry media publication date is invalid") from exc


def _publication_date(value: object) -> date:
    return _media_datetime(value).date()


# Bulletin relevance is decided from media metadata, independently of whether the layout is supported. Evidence: the index
# page is "monthly market information bulletin"; the known A-layout uploads are titled as (market information) bulletins;
# the verified Layout B upload is named by its reporting range ("April-2025-to-January-2026-final.docx.pdf") without the
# word. So a candidate is relevant when its title or file name says "bulletin", or names a "<Month> <YYYY> to <Month> <YYYY>"
# reporting range. "market" alone (e.g. an "Agricultural Market Assessment" report) is not enough.
_MONTH_NAMES = "|".join(m.lower() for m in MONTHS)
_RANGE_NAME = re.compile(rf"\b(?:{_MONTH_NAMES}) \d{{4}} to (?:{_MONTH_NAMES}) \d{{4}}\b")


def _relevant_bulletin(title: str, url: str) -> bool:
    filename = unquote(urlparse(url).path.rsplit("/", 1)[-1])
    for text in (title, filename):
        words = re.sub(r"[^a-z0-9]+", " ", text.lower())
        if re.search(r"\bbulletins?\b", words) or _RANGE_NAME.search(words):
            return True
    return False


def _decode_json(response: httpx.Response) -> object:
    try:
        return response.json()
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:  # ValueError covers JSONDecodeError and the int-digit limit
        raise AgricultureSourceError("Ministry media API returned invalid JSON") from exc


def _count_header(response: httpx.Response, name: str) -> int:
    value = response.headers.get(name)
    if value is None or not re.fullmatch(r"[0-9]{1,9}", value.strip()):
        raise AgricultureSourceError("Ministry media API pagination metadata is missing or invalid")
    return int(value.strip())


async def _search_all(client: httpx.AsyncClient, media_url: str, term: str) -> list[dict]:
    """Every item of one media search, page by page in ascending id order. The listing is complete only if every page agrees
    on X-WP-Total / X-WP-TotalPages, each page holds exactly the item count those imply, and ids strictly increase across
    pages (no repeated, reordered or shifted page). Anything else fails closed; nothing is truncated."""
    items: list = []
    expected: tuple[int, int] | None = None
    page = 1
    while True:
        response = await client.get(
            media_url,
            params={"search": term, "mime_type": "application/pdf", "per_page": MEDIA_PAGE_SIZE, "page": page,
                    "orderby": "id", "order": "asc"},
            timeout=20.0, headers=USER_AGENT, follow_redirects=False,
        )
        response.raise_for_status()  # a 3xx raises too: redirects are never followed
        total, pages = _count_header(response, "X-WP-Total"), _count_header(response, "X-WP-TotalPages")
        if pages != -(-total // MEDIA_PAGE_SIZE):
            raise AgricultureSourceError("Ministry media API pagination metadata is inconsistent")
        if pages > MAX_MEDIA_PAGES:
            raise AgricultureSourceError("Ministry media API listing exceeds the pagination limit")
        if expected is None:
            expected = (total, pages)
        elif (total, pages) != expected:
            raise AgricultureSourceError("Ministry media API listing changed during pagination")
        payload = _decode_json(response)
        if not isinstance(payload, list):
            raise AgricultureSourceError("Ministry media API returned an unexpected shape")
        if len(payload) != min(MEDIA_PAGE_SIZE, total - MEDIA_PAGE_SIZE * (page - 1)):
            raise AgricultureSourceError("Ministry media API page is incomplete")
        items.extend(payload)
        if page >= pages:
            break
        page += 1
    ids = []
    for item in items:
        if not isinstance(item, dict) or type(item.get("id")) is not int or item["id"] <= 0:
            raise AgricultureSourceError("Ministry media API contains an invalid item")
        ids.append(item["id"])
    if any(later <= earlier for earlier, later in zip(ids, ids[1:])):
        raise AgricultureSourceError("Ministry media API pages repeat or are out of order")
    return items


async def discover_bulletins(client: httpx.AsyncClient) -> list[Bulletin]:
    """Read both media searches completely and return the unique relevant official PDFs.

    Classification order, so that a relevant official PDF never disappears because its URL path is damaged:

    1. MIME: only `application/pdf` media items are PDF candidates.
    2. Authority (path syntax not consulted): a URL that is not an exact official Ministry authority is excluded.
    3. Relevance from title and file name (grouped by URL across both searches); an unrelated document is ignored.
    4. Safety, for relevant candidates only: an UNSAFE URL (not fetchable, or ambiguous upload scope) fails the collection
       (AgricultureSourceError, never requested), checked over every relevant candidate before anything else is decided.
    5. Scope: a safe, structurally valid URL outside /wp-content/uploads/*.pdf is excluded; only upload PDFs remain.

    Entries are grouped by URL across both searches before any decision, so the result never depends on search or listing
    order: a URL is relevant if any of its entries is relevant (its title is then the smallest relevant title), and every entry
    of a relevant URL must carry the same valid upload timestamp, otherwise the chronology is inconsistent (fail closed)."""
    media_url = get_settings().moa_media_url
    if not _official_url(media_url):  # configuration, not source evidence: refuse before any request
        raise RuntimeError("MOA_MEDIA_URL must be an https URL on an official Ministry host")
    entries: dict[str, list[tuple[object, str]]] = {}
    for term in SEARCH_TERMS:
        for item in await _search_all(client, media_url, term):
            url = item.get("source_url")
            if item.get("mime_type") != "application/pdf" or not _official_authority(url):
                continue
            title_obj = item.get("title") if isinstance(item.get("title"), dict) else {}
            entries.setdefault(url, []).append((item.get("date"), unescape(str(title_obj.get("rendered") or ""))))
    relevant = {}
    for url, seen in entries.items():
        titles = sorted({title for _, title in seen if _relevant_bulletin(title, url)})
        if titles:
            relevant[url] = (seen, titles[0], _classify_url(url))
    if any(kind == UNSAFE for _, _, kind in relevant.values()):  # over all candidates first: order-independent outcome
        raise AgricultureSourceError("Ministry media API lists a relevant bulletin whose URL cannot be fetched safely")
    found = []
    for url, (seen, title, kind) in relevant.items():
        if kind != UPLOAD_PDF:  # OUT_OF_SCOPE: a well-formed official URL that is not an upload PDF
            continue
        uploaded = {_media_datetime(when) for when, _ in seen}
        if len(uploaded) != 1:
            raise AgricultureSourceError("Ministry media API lists one bulletin with conflicting upload dates")
        found.append(Bulletin(url, uploaded.pop().date(), title))
    return sorted(found, key=lambda x: (x.publication_date, x.source_url))


async def fetch_pdf(client: httpx.AsyncClient, bulletin: Bulletin) -> bytes:
    if not _official_pdf(bulletin.source_url):
        raise AgricultureSourceError("Refusing non-Ministry PDF URL")
    response = await client.get(bulletin.source_url, timeout=20.0, headers=USER_AGENT, follow_redirects=False)
    response.raise_for_status()
    ctype = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if ctype != "application/pdf":
        raise AgricultureSourceError("Ministry bulletin did not return application/pdf")
    data = response.content
    if not data or len(data) > MAX_PDF_BYTES or not data.startswith(b"%PDF"):
        raise AgricultureSourceError("Ministry bulletin PDF is empty, oversized or invalid")
    return data


def extract_pdf_text(data: bytes) -> str:
    import pdfplumber

    try:
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            if not 1 <= len(pdf.pages) <= 30:
                raise AgricultureSourceError("Unexpected Ministry bulletin page count")
            parts = [page.extract_text(x_tolerance=2, y_tolerance=3) or "" for page in pdf.pages]
    except AgricultureSourceError:
        raise
    except Exception as exc:
        raise AgricultureSourceError("Ministry bulletin PDF could not be read") from exc
    text = "\n".join(parts)
    if not text.strip():
        raise AgricultureSourceError("Ministry bulletin has no usable text layer")
    return text


def _month_number(name: str) -> int:
    try:
        return MONTHS.index(name.upper()) + 1
    except ValueError as exc:
        raise AgricultureSourceError("Unknown month in bulletin") from exc


def _period(text: str) -> tuple[date, date]:
    normalized = re.sub(r"\s+", " ", text)
    month_re = "|".join(m.title() for m in MONTHS)
    match = re.search(
        rf"Bulletin\s+No\s*:\s*[^\n]*?(\d{{1,2}})\D{{0,5}}({month_re})\s+(\d{{4}})\s*(?:to|[–—-])\s*"
        rf"(\d{{1,2}})\D{{0,5}}({month_re})\s+(\d{{4}})",
        normalized,
        re.IGNORECASE,
    )
    if not match:
        raise AgricultureSourceError("Bulletin reporting period not identified")
    try:
        first = date(int(match.group(3)), _month_number(match.group(2)), int(match.group(1)))
        last = date(int(match.group(6)), _month_number(match.group(5)), int(match.group(4)))
    except ValueError as exc:  # e.g. 31 February, day 00, year 0000 (AgricultureSourceError from _month_number passes through)
        if isinstance(exc, AgricultureSourceError):
            raise
        raise AgricultureSourceError("Bulletin reporting period is not a valid calendar date") from exc
    if first > last:
        raise AgricultureSourceError("Bulletin reporting period is inverted")
    return first, last


def _month_starts(first: date, last: date) -> list[date]:
    """The first day of every month from first to last inclusive. Never computes a month after `last` (December 9999 is fine)."""
    start = first.year * 12 + first.month - 1
    count = last.year * 12 + last.month - 1 - start + 1
    return [date((start + i) // 12, (start + i) % 12 + 1, 1) for i in range(max(count, 0))]


def _numeric_tokens(value: str) -> list[Decimal]:
    tokens = re.findall(r"(?<![A-Za-z])-?\d+(?:,\d{3})*(?:\.\d+)?", value)
    try:
        return [Decimal(token.replace(",", "")) for token in tokens]
    except InvalidOperation as exc:
        raise AgricultureSourceError("Invalid numeric value in Ministry bulletin") from exc


def _between(text: str, start_pattern: str, end_pattern: str | None = None) -> str:
    start = re.search(start_pattern, text, re.IGNORECASE)
    if not start:
        raise AgricultureSourceError("Required Ministry bulletin table not found")
    tail = text[start.end():]
    if end_pattern:
        end = re.search(end_pattern, tail, re.IGNORECASE)
        if end:
            tail = tail[:end.start()]
    return tail


def _row_values(region: str, label: str, next_label: str, expected: int) -> list[Decimal]:
    match = re.search(
        rf"\b{label}\s*\(\s*Kg\s*\)\s+(.*?)(?=\s+{next_label}\s*\(\s*Kg\s*\))",
        region,
        re.IGNORECASE | re.DOTALL,
    )
    if not match:
        raise AgricultureSourceError(f"{label} grain row not found")
    values = _numeric_tokens(match.group(1))
    if len(values) != expected:
        raise AgricultureSourceError(f"{label} grain row has an unexpected column count")
    return values


def _table1_values(region: str, label: str, next_label: str) -> tuple[Decimal, Decimal]:
    match = re.search(rf"\b{label}\s+(.*?)(?=\s+{next_label}\s)", region, re.IGNORECASE | re.DOTALL)
    if not match:
        raise AgricultureSourceError(f"Table 1 {label} row not found")
    values = _numeric_tokens(match.group(1))
    if len(values) != 3:
        raise AgricultureSourceError(f"Table 1 {label} row has an unexpected column count")
    return values[0], values[1]


def parse_layout_b_text(
    text: str, *, publication_date: date, source_url: str, retrieved_at: datetime,
) -> list[AgricultureRow]:
    upper = text.upper()
    if "TABLE 3" not in upper or "PERCENTAGE CHANGE IN COMMODITY PRICES" not in upper:
        if "ZMK/MT" in upper or "NATIONAL COMMODITY AVERAGE PRICES" in upper:
            raise UnsupportedLayoutError("Known older Ministry bulletin layout is not supported")
        raise UnsupportedLayoutError("Ministry bulletin layout is not supported")
    if "ALL PRICES ARE IN ZMW" not in upper:
        raise AgricultureSourceError("Layout B currency statement is missing")

    first, last = _period(text)
    if (last.year * 12 + last.month) - (first.year * 12 + first.month) != 9:  # checked before any month list is built
        raise AgricultureSourceError("Layout B reporting period does not contain ten calendar months")
    months = _month_starts(first, last)
    if len(months) != 10:
        raise AgricultureSourceError("Layout B reporting period does not contain ten calendar months")

    table3 = _between(text, r"Table\s*3\s*:\s*Percentage\s+Change\s+in\s+Commodity\s+Prices")
    maize_pos = re.search(r"\bMaize\s*\(\s*Kg\s*\)", table3, re.IGNORECASE)
    if not maize_pos:
        raise AgricultureSourceError("Table 3 maize row not found")
    header = table3[:maize_pos.start()].upper()
    cursor = 0
    for month in months:
        name = MONTHS[month.month - 1]
        pos = header.find(name, cursor)
        if pos < 0:
            raise AgricultureSourceError("Table 3 month headings do not match the reporting period")
        cursor = pos + len(name)

    maize_all = _row_values(table3, "Maize", "Sorghum", 20)
    soya_all = _row_values(table3, "Soya\s+Beans", "Mixed\s+Beans", 20)
    maize_prices = [maize_all[i] for i in PRICE_POSITIONS]
    soya_prices = [soya_all[i] for i in PRICE_POSITIONS]
    if any(value <= 0 for value in maize_prices + soya_prices):
        raise AgricultureSourceError("Ministry grain price is not positive")

    table1 = _between(text, r"Table\s*1\s*:\s*National\s+Average\s+Commodity\s+Prices", r"Graph\s*1")
    if "ZMW/KG" not in table1.upper():
        raise AgricultureSourceError("Table 1 grain unit is not ZMW/KG")
    maize_dec, maize_jan = _table1_values(table1, "Maize", "Sorghum")
    soya_dec, soya_jan = _table1_values(table1, "Soya\s+Beans", "Mixed\s+Beans")
    if (maize_dec, maize_jan) != (maize_prices[-2], maize_prices[-1]):
        raise AgricultureSourceError("Table 1 and Table 3 maize prices disagree")
    if (soya_dec, soya_jan) != (soya_prices[-2], soya_prices[-1]):
        raise AgricultureSourceError("Table 1 and Table 3 soya prices disagree")

    rows: list[AgricultureRow] = []
    for commodity, prices in (("MAIZE", maize_prices), ("SOYA_BEANS", soya_prices)):
        for month, value in zip(months, prices, strict=True):
            rows.append(AgricultureRow(
                commodity=commodity,
                period_start=month,
                period_end=date(month.year, month.month, monthrange(month.year, month.month)[1]),
                publication_date=publication_date,
                publication_date_source="media_upload",
                source_price=value,
                normalized_zmw_per_kg=value,
                source_period_label=MONTHS[month.month - 1],
                source_url=source_url,
                retrieved_at=retrieved_at,
            ))
    return rows


def parse_pdf(data: bytes, *, publication_date: date, source_url: str, retrieved_at: datetime) -> list[AgricultureRow]:
    return parse_layout_b_text(
        extract_pdf_text(data), publication_date=publication_date, source_url=source_url, retrieved_at=retrieved_at,
    )
