"""ERB Zambia fuel prices from the official "Pump and Wholesale Prices" XLSX archive.

Verified 2026-11-12: ERB's public WordPress media API lists the archive
(`/wp-json/wp/v2/media?search=PUMP AND WHOLESALE PRICES&mime_type=application/zip`), a ZIP holding
one XLSX with sheets "Wholesale Prices" and "Retail Prices " (trailing space) of monthly prices
since 2012: Year, Month, then Petrol, Diesel, Kerosene, Jet A-1 (K/L), Low Sulphur Gas oil (K/L);
the wholesale sheet adds HFO/LPG/Bitumen columns (unit "Kg/L", ambiguous, ignored).

Precision: ERB archive prices are normalized to the official workbook's displayed ZMW
precision. Binary Excel floating-point representation is not treated as additional published
precision: cells formatted with two decimals become Decimal(f"{v:.2f}") and must equal the
stored value within float noise (1e-9); a cell whose stored value carries real precision hidden
by the format is rejected and counted, never rounded. "General" cells display up to 15
significant digits, so they are normalized through that representation (retail/public pump
prices use the official displayed 2dp precision; some wholesale cells carry higher precision and
are kept only where the workbook presents it rather than hiding it behind a 2dp format). Any
other number format, header or sheet fails the parse; an unusable single value (junk text,
non-finite, zero/negative) is a counted cell rejection. "-", blank and missing cells are "not
published" (None), never zero. Nothing is interpolated or forward-filled.

Duplicates: all non-missing observations of a month/product are tracked before any is rejected.
Identical usable duplicates collapse; if they differ, or any is rejected, the whole product-month
is ambiguous (no effective day to order them) and omitted. A "-" next to a valid value is not a
competing observation.
"""

import io
import lzma
import math
import re
import zipfile
import zlib
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Context, Decimal
from urllib.parse import urlsplit

import httpx

from app.config import get_settings

ERB_HOST = "www.erb.org.zm"
ERB_USER_AGENT = "ZM-Terminal/0.1 (ERB Zambia fuel adapter)"
ERB_TIMEOUT_SECONDS = 20.0
MAX_ZIP_BYTES = 5_000_000
MAX_XLSX_BYTES = 20_000_000
MAX_UNCOMPRESSED_BYTES = 100_000_000

MONTHS = {m: i for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June", "July", "August", "September",
     "October", "November", "December"], 1)}
TWO_DP_FORMATS = {"0.00", "#,##0.00"}
PRODUCT_COLUMNS = {  # header -> (product, unit)
    "Petrol (K/L)": ("PETROL", "litre"), "Diesel (K/L)": ("DIESEL", "litre"),
    "Kerosene (K/L)": ("KEROSENE", "litre"), "Jet A-1 (K/L)": ("JET_A1", "litre"),
    "Low Sulphur Gas oil (K/L)": ("LSGO", "litre"),
}
# Failures zipfile raises on source-controlled bytes (beyond BadZipFile): a UTF-8-flagged member name that is not UTF-8 (raised
# while the directory is read), encrypted entries, unsupported or corrupt compression. Never ValueError at large: our own
# FuelArchiveError is one and must pass through unchanged.
_ZIP_ERRORS = (zipfile.BadZipFile, UnicodeDecodeError, zlib.error, lzma.LZMAError, EOFError, OSError, RuntimeError,
               NotImplementedError)
_MEDIA_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}")  # WordPress "date" (site-local, no zone)
IGNORED_COLUMNS = {"HFO (Kg/L)", "LPG (Kg/L)", "Bitumen (Kg/L)"}  # unit is ambiguous; not modelled
SHEETS = {  # stripped sheet name -> price_type
    "Retail Prices": "retail", "Wholesale Prices": "wholesale",
}
EXPECTED_HEADERS = {
    "retail": ["Year", "Month", "Petrol (K/L)", "Diesel (K/L)", "Kerosene (K/L)", "Jet A-1 (K/L)",
               "Low Sulphur Gas oil (K/L)"],
    "wholesale": ["Year", "Month", "Petrol (K/L)", "Diesel (K/L)", "Kerosene (K/L)", "Jet A-1 (K/L)",
                  "HFO (Kg/L)", "LPG (Kg/L)", "Bitumen (Kg/L)", "Low Sulphur Gas oil (K/L)"],
}


class FuelArchiveError(ValueError):
    """The workbook is not in the verified layout, or contains an unusable value."""


class _InvalidValue(FuelArchiveError):
    """A single cell's value is unusable (junk text, non-finite, zero/negative)."""


class _HiddenPrecision(Exception):
    pass


@dataclass(frozen=True)
class FuelRow:
    effective_date: date
    product: str
    price_type: str
    price_zmw: Decimal
    unit: str


@dataclass
class ParseStats:
    records_examined: int = 0
    valid_rows: int = 0
    missing_cells: int = 0
    hidden_precision_cells: int = 0
    invalid_value_cells: int = 0
    ambiguous_duplicate_cells: int = 0
    identical_duplicate_cells: int = 0


def normalize_price(value: object, number_format: str) -> Decimal | None:
    """One price cell -> Decimal at displayed precision, None if not published.

    Raises FuelArchiveError for unusable values/formats and _HiddenPrecision when the stored
    value carries precision the two-decimal display hides.
    """
    if value is None or (isinstance(value, str) and value.strip() in ("", "-")):
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _InvalidValue("Unexpected price cell type")
    try:
        number = float(value)
    except OverflowError as exc:  # an integer cell too large for a float: an unusable value, counted like any other
        raise _InvalidValue("Price must be finite and positive") from exc
    if not math.isfinite(number) or number <= 0:
        raise _InvalidValue("Price must be finite and positive")
    if number_format in TWO_DP_FORMATS:
        price = Decimal(f"{number:.2f}")
        if abs(float(price) - number) > 1e-9:
            raise _HiddenPrecision()
        return price
    if number_format == "General":
        price = Decimal(f"{number:.15g}")
        if price.as_tuple().exponent < -8:
            raise _InvalidValue("Unexpected decimal precision")
        if price.as_tuple().exponent <= -2:
            return price
        # Padding to two places is exact; a local context sized to the result keeps it independent of the ambient Decimal
        # context (the default 28 digits cannot hold 1e26 at two places, and a caller may have lowered the precision).
        return price.quantize(Decimal("0.01"), context=Context(prec=price.adjusted() + 3))
    raise FuelArchiveError("Unexpected number format")


def parse_workbook(source: bytes) -> tuple[list[FuelRow], ParseStats]:
    """Parse the whole archive workbook; never partially returns on a layout failure."""
    from openpyxl import load_workbook  # lazy: only the import job needs it, not the API runtime

    try:
        book = load_workbook(io.BytesIO(source), data_only=True)
    except Exception as exc:  # corrupt/unsupported file; do not leak library internals
        raise FuelArchiveError("Workbook could not be read") from exc
    try:  # not a catch: the workbook is closed whatever the outcome; validation errors propagate unchanged
        sheets = {}
        for ws in book.worksheets:
            kind = SHEETS.get(ws.title.strip())
            if kind:
                if kind in sheets:
                    raise FuelArchiveError("Duplicate worksheet")
                sheets[kind] = ws
        if set(sheets) != {"retail", "wholesale"}:
            raise FuelArchiveError("Unexpected worksheets")
        stats = ParseStats()
        rows: list[FuelRow] = []
        for kind in ("retail", "wholesale"):
            rows.extend(_parse_sheet(sheets[kind], kind, stats))
    finally:
        book.close()
    stats.valid_rows = len(rows)
    return rows, stats


def _parse_sheet(ws, kind: str, stats: ParseStats) -> list[FuelRow]:
    expected = EXPECTED_HEADERS[kind]
    width = len(expected)
    header = [c.value.strip() if isinstance(c.value, str) else c.value for c in ws[1]]
    if header[:width] != expected or any(h is not None for h in header[width:]):
        raise FuelArchiveError("Unexpected worksheet header")
    # Every non-missing source observation per business key (month, product) is recorded BEFORE any
    # is discarded, so a rejected duplicate can never leave its valid sibling looking unambiguous.
    # None marks an observation rejected for a value problem; a missing cell ("-", blank) is no
    # observation at all and never competes with a published value.
    seen: dict[tuple[date, str], list[Decimal | None]] = {}
    units: dict[str, str] = {}
    for row in ws.iter_rows(min_row=2):
        year, month = row[0].value, row[1].value
        cells = row[:width]
        extra = [c.value for c in row[width:]]
        if any(v not in (None, "") for v in extra):
            raise FuelArchiveError("Unexpected data outside the verified columns")
        if year is None and month is None:
            if any(c.value not in (None, "") for c in cells[2:]):
                raise FuelArchiveError("Price row without a date")
            continue
        if not isinstance(year, int) or isinstance(year, bool) or not 2000 <= year <= 2100:
            raise FuelArchiveError("Invalid year")
        if not isinstance(month, str) or month.strip() not in MONTHS:
            raise FuelArchiveError("Invalid month")
        effective = date(year, MONTHS[month.strip()], 1)
        stats.records_examined += 1
        for cell, head in zip(cells[2:], expected[2:]):
            if head in IGNORED_COLUMNS:
                continue
            product, unit = PRODUCT_COLUMNS[head]
            units[product] = unit
            try:
                price = normalize_price(cell.value, cell.number_format)
            except _HiddenPrecision:
                stats.hidden_precision_cells += 1
                price = None
            except _InvalidValue:
                stats.invalid_value_cells += 1
                price = None
            else:
                if price is None:
                    stats.missing_cells += 1
                    continue
            seen.setdefault((effective, product), []).append(price)
    out: list[FuelRow] = []
    for (effective, product), observations in sorted(seen.items()):
        if len(observations) > 1:
            usable = {p for p in observations if p is not None}
            if None in observations or len(usable) > 1:
                # Competing observations (different prices, or one unusable) and no effective day to
                # order them: ambiguous, so none is used. Never resolved by row order.
                stats.ambiguous_duplicate_cells += 1
                continue
            stats.identical_duplicate_cells += 1
        if observations[0] is None:
            continue  # a single rejected observation: no price, already counted
        out.append(FuelRow(effective, product, kind, observations[0], units[product]))
    return out


# ---------------- official source retrieval (no files are written) ----------------
def _is_erb_url(url: object) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:  # unparseable (e.g. "https://["): certainly not the ERB host
        return False
    return parts.scheme == "https" and parts.netloc == ERB_HOST


def _media_date(item: dict) -> datetime:
    """The candidate's WordPress `date`, used only to choose the newest archive (never as a publication time). A missing or
    malformed date fails closed: it must not win, or lose, the selection by arbitrary string order."""
    value = item.get("date")
    if not isinstance(value, str) or not _MEDIA_DATE.fullmatch(value):
        raise FuelArchiveError("Unexpected media listing date")
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise FuelArchiveError("Unexpected media listing date") from exc


async def fetch_archive(client: httpx.AsyncClient) -> tuple[bytes, str]:
    """Locate the archive through ERB's media API and return (xlsx bytes, archive URL)."""
    meta = await client.get(
        get_settings().erb_media_url,
        params={"search": "PUMP AND WHOLESALE PRICES", "mime_type": "application/zip", "per_page": "10",
                "orderby": "date", "order": "desc", "_fields": "date,source_url,mime_type"},
        timeout=ERB_TIMEOUT_SECONDS, headers={"User-Agent": ERB_USER_AGENT, "Accept": "application/json"},
    )
    meta.raise_for_status()
    try:  # only the decode of the listing body: malformed JSON, invalid UTF-8 or pathological nesting is a source error
        items = meta.json()
    except (ValueError, RecursionError) as exc:
        raise FuelArchiveError("Unexpected media listing") from exc
    if not isinstance(items, list):
        raise FuelArchiveError("Unexpected media listing")
    candidates = [
        i for i in items if isinstance(i, dict) and _is_erb_url(i.get("source_url"))
        and re.fullmatch(r".*/PUMP-AND-WHOLESALE-PRICES[^/]*\.zip", i["source_url"], re.IGNORECASE)
    ]
    if not candidates:
        raise FuelArchiveError("Official archive not found")
    dated = [(_media_date(i), i["source_url"]) for i in candidates]
    newest = max(when for when, _ in dated)
    urls = {u for when, u in dated if when == newest}  # an exact duplicate entry (same URL, same date) is harmless
    if len(urls) != 1:  # distinct archives at the newest date: never decided by listing order, nothing is downloaded
        raise FuelArchiveError("Ambiguous newest ERB fuel archive")
    url = urls.pop()
    data = bytearray()
    async with client.stream("GET", url, timeout=ERB_TIMEOUT_SECONDS,
                             headers={"User-Agent": ERB_USER_AGENT}) as response:
        response.raise_for_status()
        async for chunk in response.aiter_bytes():
            data += chunk
            if len(data) > MAX_ZIP_BYTES:
                raise FuelArchiveError("Archive is larger than expected")
    return _extract_xlsx(bytes(data)), url


def _extract_xlsx(zip_bytes: bytes) -> bytes:
    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
            files = [i for i in archive.infolist() if not i.is_dir()]
            if len(files) != 1 or not files[0].filename.lower().endswith(".xlsx") or ".." in files[0].filename:
                raise FuelArchiveError("Unexpected archive contents")
            if files[0].file_size > MAX_XLSX_BYTES:
                raise FuelArchiveError("Workbook is larger than expected")
            data = archive.read(files[0])
    except _ZIP_ERRORS as exc:
        raise FuelArchiveError("Archive could not be read") from exc
    try:  # guard against a decompression bomb inside the workbook itself
        with zipfile.ZipFile(io.BytesIO(data)) as workbook:
            if sum(i.file_size for i in workbook.infolist()) > MAX_UNCOMPRESSED_BYTES:
                raise FuelArchiveError("Workbook is larger than expected")
    except _ZIP_ERRORS as exc:
        raise FuelArchiveError("Workbook could not be read") from exc
    return data
