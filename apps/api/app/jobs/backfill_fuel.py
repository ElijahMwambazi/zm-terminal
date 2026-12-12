"""Manual, bounded ERB fuel-price import from the official Pump and Wholesale Prices archive.

    python -m app.jobs.backfill_fuel --from 2012-01-01 [--to 2026-11-12] [--dry-run]

Locates the official archive via ERB's WordPress media API, downloads it into memory (nothing
is written to disk), parses the whole workbook first (a layout/format surprise fails the job),
keeps rows whose pricing month falls in the requested range, and persists them in one
transaction through the conflict-aware store (new = insert, identical = already present,
different = conflict and nothing is written). `--dry-run` never touches PostgreSQL. Only
counts are printed: no prices, no workbook content. See app.services.erb_fuel for the
precision rule.

Observability (non-dry-run only; docs/design/market-data-observability.md, "Fourth producer: ERB fuel archive"): one
source check and at most one ingestion attempt per run, under the stable pair (fuel.prices.monthly,
erb.pump_wholesale_archive), for the combined retail/wholesale archive import. The SUCCESS check is recorded only after the
media listing, archive download, ZIP/XLSX checks and the complete parse succeeded and at least one usable observation
survived; its latest observation is the newest pricing MONTH with a usable retail or wholesale row (never the requested
range, never a worksheet row that yielded nothing), with published_at NULL (the WordPress media date is not a publication
time). Missing, hidden-precision, invalid and ambiguous cells are data quality/coverage, not source failures; an archive with
no usable observation at all is source.invalid_response. Errors: source.http_error / source.invalid_response (no attempt),
then, only when rows are selected, an attempt linked to the check -> Fuel store -> terminal result (success, including a
no-op; or store.conflict / store.error). Range errors are caller errors found before any request: nothing is recorded. Each
record is its own transaction; ledger failures fail the job closed and a failed terminal result leaves the attempt open. No
ids are printed. The build-ups PDF importer is not a producer.
"""

import argparse
import asyncio
import sys
from collections.abc import Callable
from datetime import date, datetime, timezone

import httpx

from app.services import erb_fuel
from app.services.data_freshness import Observation, ObservationId, SourceCheck, SourceCheckState
from app.services.data_observability import (IngestionOutcome, finish_ingestion_attempt, record_source_check,
                                             start_ingestion_attempt)
from app.services.fuel_store import FuelConflictError, save_fuel_prices

# Observability persistence identity (stable; part of the ledger contract, never derived from the range, products, price
# types, the archive URL or the media item).
OBSERVABILITY_DATASET_KEY = "fuel.prices.monthly"
OBSERVABILITY_SOURCE_KEY = "erb.pump_wholesale_archive"
# The bounded error vocabulary of this producer. Never exception text.
SOURCE_HTTP_ERROR = "source.http_error"
SOURCE_INVALID_RESPONSE = "source.invalid_response"
STORE_CONFLICT = "store.conflict"
STORE_ERROR = "store.error"


def validate_range(start: date, end: date, *, today: date) -> None:
    if start > end:
        raise ValueError("--from must not be after --to")
    if end > today:
        raise ValueError("--to must not be in the future")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


async def _record_check(check: SourceCheck, engine, error_code: str | None = None) -> int:
    return await asyncio.to_thread(record_source_check, OBSERVABILITY_DATASET_KEY, OBSERVABILITY_SOURCE_KEY, check,
                                   error_code=error_code, engine=engine)


async def _finish(attempt_id: int, clock: Callable[[], datetime], engine, outcome: IngestionOutcome,
                  error_code: str | None = None) -> None:
    await asyncio.to_thread(finish_ingestion_attempt, attempt_id, finished_at=clock(), outcome=outcome, error_code=error_code,
                            engine=engine)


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
    validate_range(start, end, today=now.date())  # a caller error before any request: no source check
    if client is None:
        async with httpx.AsyncClient() as owned:
            return await run_backfill(start, end, dry_run=dry_run, client=owned, engine=engine, now=now, clock=clock)
    try:
        workbook, url = await erb_fuel.fetch_archive(client)
        rows, stats = erb_fuel.parse_workbook(workbook)  # the complete parse; never partial
        if not rows:  # a historical archive with no usable observation cannot evidence a latest month
            raise erb_fuel.FuelArchiveError("No usable fuel observations in the archive")
    except httpx.HTTPError:
        if not dry_run:
            await _record_check(SourceCheck(SourceCheckState.ERROR, clock()), engine, SOURCE_HTTP_ERROR)
        raise
    except erb_fuel.FuelArchiveError:
        if not dry_run:
            await _record_check(SourceCheck(SourceCheckState.ERROR, clock()), engine, SOURCE_INVALID_RESPONSE)
        raise
    source_check_id = None
    if not dry_run:  # the newest month a usable retail/wholesale observation survives in (a worksheet row alone is not one)
        newest = max(r.effective_date for r in rows)
        latest = Observation(ObservationId.month(newest.year, newest.month), published_at=None)  # never the media date
        source_check_id = await _record_check(SourceCheck(SourceCheckState.SUCCESS, clock(), latest), engine)
    selected = [r for r in rows if start <= r.effective_date <= end]
    result = {
        "records_examined": stats.records_examined, "valid_rows": len(rows), "in_range": len(selected),
        "missing_cells": stats.missing_cells, "hidden_precision_cells": stats.hidden_precision_cells, "invalid_value_cells": stats.invalid_value_cells,
        "ambiguous_duplicate_cells": stats.ambiguous_duplicate_cells, "inserted": 0, "already_present": 0,
        "conflicts": 0,
    }
    if selected and not dry_run:  # the attempt is recorded BEFORE persistence starts, linked to this run's SUCCESS check
        attempt_id = await asyncio.to_thread(start_ingestion_attempt, OBSERVABILITY_DATASET_KEY, OBSERVABILITY_SOURCE_KEY,
                                             started_at=clock(), source_check_id=source_check_id, engine=engine)
        try:
            result["inserted"], result["already_present"] = await asyncio.to_thread(
                save_fuel_prices, selected, retrieved_at=now, source_url=url, engine=engine)
        except FuelConflictError:
            await _finish(attempt_id, clock, engine, IngestionOutcome.ERROR, STORE_CONFLICT)
            raise
        except Exception:
            await _finish(attempt_id, clock, engine, IngestionOutcome.ERROR, STORE_ERROR)
            raise
        await _finish(attempt_id, clock, engine, IngestionOutcome.SUCCESS)  # a no-op (all already present) is a success too
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.jobs.backfill_fuel", description=__doc__.split("\n")[0])
    parser.add_argument("--from", dest="start", type=date.fromisoformat, required=True, metavar="YYYY-MM-DD")
    parser.add_argument("--to", dest="end", type=date.fromisoformat, metavar="YYYY-MM-DD", help="default: today (UTC)")
    parser.add_argument("--dry-run", action="store_true", help="fetch and validate only; never touches PostgreSQL")
    args = parser.parse_args(argv)
    end = args.end or datetime.now(timezone.utc).date()
    try:
        result = asyncio.run(run_backfill(args.start, end, dry_run=args.dry_run))
    except FuelConflictError as exc:
        print(f"backfill failed: {exc} (conflicts={exc.count})", file=sys.stderr)
        return 1
    except (erb_fuel.FuelArchiveError, ValueError) as exc:
        print(f"backfill failed: {exc}", file=sys.stderr)
        return 1
    except httpx.HTTPError as exc:
        print(f"backfill failed: ERB request error ({type(exc).__name__})", file=sys.stderr)
        return 1
    except Exception as exc:  # database etc.; never print connection strings
        print(f"backfill failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(("dry-run " if args.dry_run else "") + " ".join(f"{k}={v}" for k, v in result.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
