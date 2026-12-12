"""Manual Ministry of Agriculture national-average grain-price import.

    python -m app.jobs.backfill_agriculture --from 2025-04 [--to 2026-01] [--dry-run]

Discovers official Ministry PDFs through the public WordPress media API, accepts the verified
Layout B family only, parses the complete document before persistence, then writes one atomic
batch. Output is counts only; raw PDF text and prices are never logged or stored.

Observability (non-dry-run only; docs/design/market-data-observability.md, "Fifth producer: Ministry agriculture bulletins"):
one source check and at most one ingestion attempt per run, under the stable pair (agriculture.maize_soya.monthly,
moa.market_bulletins), for the whole collection (never per commodity or per bulletin). The SUCCESS check is recorded only after
every page of both media searches, the download and classification of every relevant bulletin, the strict parse of every
supported one, the rejection of any observation after the current UTC month, the cross-publication reconciliation and the
source-evolution check succeeded; its latest observation is the newest MONTH among the
deduplicated usable rows (never the requested range, the media date or a file name), with published_at NULL (the media upload
date is date-level provenance, not a publication instant). An unsupported layout strictly older than the newest supported
bulletin is historical coverage (counted); an unsupported bulletin on or after that date, or a collection with no supported
bulletin, means the importer no longer understands the current source: source.unsupported_layout. An empty relevant collection,
incomplete pagination, conflicting upload dates, future observations and conflicting publications are
source.invalid_response; transport/status failures are source.http_error. None of these starts
an attempt. Then, only when rows are selected: an attempt linked to the check -> Agriculture store -> terminal result (success,
including a no-op; or store.conflict / store.error). Range errors are caller errors found before any request: nothing is
recorded. Each record is its own transaction; ledger failures fail the job closed and a failed terminal result leaves the
attempt open. No ids are printed.
"""

import argparse
import asyncio
import ssl
import sys
from collections.abc import Callable
from datetime import date, datetime, timezone

import httpx

from app.config import get_settings
from app.services import moa_agriculture
from app.services.agriculture_store import AgricultureConflictError, save_agriculture_prices
from app.services.data_freshness import Observation, ObservationId, SourceCheck, SourceCheckState
from app.services.data_observability import (IngestionOutcome, finish_ingestion_attempt, record_source_check,
                                             start_ingestion_attempt)

# Observability persistence identity (stable; part of the ledger contract, never derived from the range, a commodity, a
# bulletin URL, a publication date, a search term or a document title).
OBSERVABILITY_DATASET_KEY = "agriculture.maize_soya.monthly"
OBSERVABILITY_SOURCE_KEY = "moa.market_bulletins"
# The bounded error vocabulary of this producer. Never exception text.
SOURCE_HTTP_ERROR = "source.http_error"
SOURCE_INVALID_RESPONSE = "source.invalid_response"
SOURCE_UNSUPPORTED_LAYOUT = "source.unsupported_layout"
STORE_CONFLICT = "store.conflict"
STORE_ERROR = "store.error"


def parse_month(value: str) -> date:
    try:
        parsed = date.fromisoformat(f"{value}-01")
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected YYYY-MM") from exc
    if len(value) != 7:
        raise argparse.ArgumentTypeError("expected YYYY-MM")
    return parsed


def validate_range(start: date, end: date, *, today: date) -> None:
    current = date(today.year, today.month, 1)
    if start > end:
        raise ValueError("--from must not be after --to")
    if end > current:
        raise ValueError("--to must not be in the future")


def _ssl_context() -> ssl.SSLContext:
    settings = get_settings()
    context = ssl.create_default_context()
    if settings.moa_ca_bundle:
        context.load_verify_locations(cafile=settings.moa_ca_bundle)
    return context


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


async def _record_check(check: SourceCheck, engine, error_code: str | None = None) -> int:
    return await asyncio.to_thread(record_source_check, OBSERVABILITY_DATASET_KEY, OBSERVABILITY_SOURCE_KEY, check,
                                   error_code=error_code, engine=engine)


async def _finish(attempt_id: int, clock: Callable[[], datetime], engine, outcome: IngestionOutcome,
                  error_code: str | None = None) -> None:
    await asyncio.to_thread(finish_ingestion_attempt, attempt_id, finished_at=clock(), outcome=outcome, error_code=error_code,
                            engine=engine)


async def _read_collection(client: httpx.AsyncClient, now: datetime):
    """Discover, download, classify and parse the whole relevant collection, reconcile repeated observations and apply the
    source-evolution rule. Returns (bulletins, supported count, unsupported count, unique rows) or raises."""
    bulletins = await moa_agriculture.discover_bulletins(client)
    if not bulletins:  # a historical collection that suddenly lists nothing relevant is not "no publication"
        raise moa_agriculture.AgricultureSourceError("No relevant Ministry bulletin discovered")
    all_rows = []
    supported_dates: list[date] = []
    unsupported_dates: list[date] = []
    for bulletin in bulletins:
        data = await moa_agriculture.fetch_pdf(client, bulletin)
        try:
            rows = moa_agriculture.parse_pdf(
                data, publication_date=bulletin.publication_date,
                source_url=bulletin.source_url, retrieved_at=now,
            )
        except moa_agriculture.UnsupportedLayoutError:
            unsupported_dates.append(bulletin.publication_date)
            continue
        supported_dates.append(bulletin.publication_date)
        all_rows.extend(rows)

    # An observation after the current UTC month (the same clock and month rule as the range check) cannot be genuine. It is
    # rejected over the whole collection, before reconciliation, latest selection or the range filter: a historical request
    # must not hide future source evidence.
    utc_now = now.astimezone(timezone.utc) if now.tzinfo is not None else now
    current_month = date(utc_now.year, utc_now.month, 1)
    if any(row.period_start > current_month for row in all_rows):
        raise moa_agriculture.AgricultureSourceError("Ministry bulletin reports a future observation period")

    # Collapse repeated publication of the same observation only when the value is identical.
    unique = {}
    for row in all_rows:
        identity = (
            row.provider, row.commodity, row.period_start, row.period_end, row.grade, row.variety,
            row.location_scope, row.location, row.source_unit,
        )
        existing = unique.get(identity)
        if existing is not None and (
            existing.source_price != row.source_price
            or existing.normalized_zmw_per_kg != row.normalized_zmw_per_kg
        ):
            raise moa_agriculture.AgricultureSourceError("Conflicting Ministry publications for the same observation")
        unique[identity] = row

    # Source evolution: an unsupported layout older than the newest supported bulletin is historical coverage; one on or after
    # it (same date included) is unresolved content at the current source vintage, so nothing may claim the source is current.
    if not supported_dates:
        raise moa_agriculture.UnsupportedLayoutError("No Ministry bulletin uses a supported layout")
    if any(d >= max(supported_dates) for d in unsupported_dates):
        raise moa_agriculture.UnsupportedLayoutError("The current Ministry bulletin uses an unsupported layout")
    if not unique:  # a supported parse always yields rows; never let an empty set evidence a latest month
        raise moa_agriculture.AgricultureSourceError("No usable Ministry observations")
    return bulletins, len(supported_dates), len(unsupported_dates), unique


async def run_backfill(
    start: date, end: date, *, dry_run: bool = False, client: httpx.AsyncClient | None = None,
    engine=None, now: datetime | None = None, clock: Callable[[], datetime] | None = None,
) -> dict[str, int]:
    """`now` keeps its meaning: today for the range check and the stored retrieved_at. `clock` gives the observability event
    times (checked_at, started_at, finished_at), read when each event happens; it defaults to the system UTC clock, or to the
    fixed `now` when only `now` was supplied (deterministic legacy calls). A dry run touches no database."""
    if clock is None:
        clock = (lambda: now) if now is not None else _utc_now
    now = now or _utc_now()
    # The importer's calendar is UTC: an aware `now` in another offset is converted (2026-12-01T00:30+02:00 is still November);
    # a naive `now` is taken as UTC, as before.
    utc_now = now.astimezone(timezone.utc) if now.tzinfo is not None else now
    validate_range(start, end, today=utc_now.date())  # a caller error before any request: no source check
    if client is None:
        async with httpx.AsyncClient(verify=_ssl_context()) as owned:
            return await run_backfill(start, end, dry_run=dry_run, client=owned, engine=engine, now=now, clock=clock)

    try:
        bulletins, supported, unsupported, unique = await _read_collection(client, now)
    except httpx.HTTPError:
        if not dry_run:
            await _record_check(SourceCheck(SourceCheckState.ERROR, clock()), engine, SOURCE_HTTP_ERROR)
        raise
    except moa_agriculture.UnsupportedLayoutError:  # before AgricultureSourceError: it is a subclass
        if not dry_run:
            await _record_check(SourceCheck(SourceCheckState.ERROR, clock()), engine, SOURCE_UNSUPPORTED_LAYOUT)
        raise
    except moa_agriculture.AgricultureSourceError:
        if not dry_run:
            await _record_check(SourceCheck(SourceCheckState.ERROR, clock()), engine, SOURCE_INVALID_RESPONSE)
        raise
    source_check_id = None
    if not dry_run:  # the newest month among the reconciled usable rows, whatever range was requested
        newest = max(row.period_start for row in unique.values())
        latest = Observation(ObservationId.month(newest.year, newest.month), published_at=None)  # never the media date
        source_check_id = await _record_check(SourceCheck(SourceCheckState.SUCCESS, clock(), latest), engine)

    selected = [row for row in unique.values() if start <= row.period_start <= end]
    selected.sort(key=lambda row: (row.period_start, row.commodity))
    result = {
        "documents_discovered": len(bulletins),
        "documents_supported": supported,
        "documents_unsupported": unsupported,
        "observations_parsed": len(unique),
        "in_range": len(selected),
        "maize_observations": sum(row.commodity == "MAIZE" for row in selected),
        "soya_observations": sum(row.commodity == "SOYA_BEANS" for row in selected),
        "inserted": 0,
        "already_present": 0,
        "conflicts": 0,
    }
    if selected and not dry_run:  # the attempt is recorded BEFORE persistence starts, linked to this run's SUCCESS check
        attempt_id = await asyncio.to_thread(start_ingestion_attempt, OBSERVABILITY_DATASET_KEY, OBSERVABILITY_SOURCE_KEY,
                                             started_at=clock(), source_check_id=source_check_id, engine=engine)
        try:
            result["inserted"], result["already_present"] = await asyncio.to_thread(
                save_agriculture_prices, selected, engine=engine,
            )
        except AgricultureConflictError:
            await _finish(attempt_id, clock, engine, IngestionOutcome.ERROR, STORE_CONFLICT)
            raise
        except Exception:
            await _finish(attempt_id, clock, engine, IngestionOutcome.ERROR, STORE_ERROR)
            raise
        await _finish(attempt_id, clock, engine, IngestionOutcome.SUCCESS)  # a no-op (all already present) is a success too
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.jobs.backfill_agriculture", description=__doc__.split("\n")[0],
    )
    parser.add_argument("--from", dest="start", type=parse_month, required=True, metavar="YYYY-MM")
    parser.add_argument("--to", dest="end", type=parse_month, metavar="YYYY-MM", help="default: current UTC month")
    parser.add_argument("--dry-run", action="store_true", help="fetch and validate only; never touches PostgreSQL")
    args = parser.parse_args(argv)
    now = datetime.now(timezone.utc)
    end = args.end or date(now.year, now.month, 1)
    try:
        result = asyncio.run(run_backfill(args.start, end, dry_run=args.dry_run, now=now))
    except AgricultureConflictError as exc:
        print(f"backfill failed: agriculture persistence conflict (conflicts={exc.count})", file=sys.stderr)
        return 1
    except moa_agriculture.AgricultureSourceError as exc:
        print(f"backfill failed: {exc}", file=sys.stderr)
        return 1
    except httpx.HTTPError as exc:
        print(f"backfill failed: Ministry request error ({type(exc).__name__})", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"backfill failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(("dry-run " if args.dry_run else "") + " ".join(f"{k}={v}" for k, v in result.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
