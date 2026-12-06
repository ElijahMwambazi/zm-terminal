"""Manual, bounded Brent/WTI monthly import from the official World Bank Pink Sheet workbook.

    python -m app.jobs.backfill_oil --from 2025-01 [--to 2026-10] [--dry-run]

Discovers the monthly workbook on the World Bank Commodity Markets page, downloads it once (no API key), parses it
strictly, then stores the requested months in one atomic transaction. Months outside the workbook, and months a
series does not publish, are never invented. Prints counts only; no raw workbook or price series is stored or logged.

Revisions: observed historical values may differ across versions of the workbook. The importer never overwrites a
stored month. If a stored month differs from the published value, the whole import stops and names the benchmark and
month (never a price); nothing is written. To keep importing newer, non-conflicting months, narrow `--from` past the
conflicting month. Revision/version modelling is deferred to a future milestone.

--dry-run validates discovery, workbook structure, parsing and range selection, but it does not query or write
PostgreSQL, so it cannot detect conflicts against values already stored.

Observability (non-dry-run only; docs/design/market-data-observability.md, "Third producer: World Bank Oil benchmarks"): one
source check and at most one ingestion attempt per run, under the stable pair (oil.benchmarks.monthly, worldbank.pink_sheet),
for the combined Brent/WTI workbook import. The SUCCESS check is recorded only after discovery, download, the safety checks and
the complete strict parse succeeded; its latest observation is the newest month in which Brent or WTI actually publishes a value
(not merely the newest workbook row, and never the requested range), with published_at NULL: the workbook's "Updated on" date
stays Oil storage provenance and is not promoted to an instant. A benchmark's missing cell is coverage, not a source failure.
Errors: source.http_error / source.invalid_response (no attempt), then, only when months are selected, an attempt linked to the
check -> Oil store -> terminal result (success, including a no-op; or store.conflict / store.error). A range error found after
the parse keeps the SUCCESS check and starts no attempt. Each record is its own transaction; ledger failures fail the job
closed and a failed terminal result leaves the attempt open. No ids are printed.
"""

import argparse
import asyncio
import re
import sys
from collections.abc import Callable
from datetime import date, datetime, timezone

import httpx

from app.services.data_freshness import Observation, ObservationId, SourceCheck, SourceCheckState
from app.services.data_observability import (IngestionOutcome, finish_ingestion_attempt, record_source_check,
                                             start_ingestion_attempt)
from app.services.oil_store import OilConflictError, save_oil_observations
from app.services.worldbank_oil import (
    WorldBankOilError, discover_workbook_url, download_workbook, new_client, parse_workbook,
)

_MONTH = re.compile(r"([0-9]{4})-(0[1-9]|1[0-2])")

# Observability persistence identity (stable; part of the ledger contract, never derived from the range, benchmarks or URL).
OBSERVABILITY_DATASET_KEY = "oil.benchmarks.monthly"
OBSERVABILITY_SOURCE_KEY = "worldbank.pink_sheet"
# The bounded error vocabulary of this producer. Never exception text.
SOURCE_HTTP_ERROR = "source.http_error"
SOURCE_INVALID_RESPONSE = "source.invalid_response"
STORE_CONFLICT = "store.conflict"
STORE_ERROR = "store.error"


class BackfillError(Exception):
    pass


def parse_month(text: str) -> date:
    match = _MONTH.fullmatch(text)
    if not match:
        raise argparse.ArgumentTypeError("expected YYYY-MM")
    return date(int(match.group(1)), int(match.group(2)), 1)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


async def _record_check(check: SourceCheck, engine, error_code: str | None = None) -> int:
    return await asyncio.to_thread(record_source_check, OBSERVABILITY_DATASET_KEY, OBSERVABILITY_SOURCE_KEY, check,
                                   error_code=error_code, engine=engine)


async def _finish(attempt_id: int, clock: Callable[[], datetime], engine, outcome: IngestionOutcome,
                  error_code: str | None = None) -> None:
    await asyncio.to_thread(finish_ingestion_attempt, attempt_id, finished_at=clock(), outcome=outcome, error_code=error_code,
                            engine=engine)


async def _fetch(client: httpx.AsyncClient) -> tuple[str, bytes]:
    url = await discover_workbook_url(client)
    return url, await download_workbook(client, url)


async def run_import(
    start: date, end: date | None, *, dry_run: bool = False, client: httpx.AsyncClient | None = None,
    engine=None, now: datetime | None = None, clock: Callable[[], datetime] | None = None,
) -> dict[str, int]:
    """`now` keeps its meaning: the retrieval instant (stored retrieved_at; its date bounds the "Updated on" check). `clock` gives
    the observability event times (checked_at, started_at, finished_at), read when each event happens; it defaults to the system
    UTC clock, or to the fixed `now` when only `now` was supplied (deterministic legacy calls). A dry run touches no database."""
    if clock is None:
        clock = (lambda: now) if now is not None else _utc_now
    now = now or _utc_now()
    if end is not None and start > end:
        raise BackfillError("--from must not be after --to")  # explicit range: no request, no source check
    try:
        if client is None:
            async with new_client() as owned:
                url, source = await _fetch(owned)
        else:
            url, source = await _fetch(client)
        book = parse_workbook(source, today=now.date())  # the complete strict parse; never partial
    except httpx.HTTPError:
        if not dry_run:
            await _record_check(SourceCheck(SourceCheckState.ERROR, clock()), engine, SOURCE_HTTP_ERROR)
        raise
    except WorldBankOilError:
        if not dry_run:
            await _record_check(SourceCheck(SourceCheckState.ERROR, clock()), engine, SOURCE_INVALID_RESPONSE)
        raise
    source_check_id = None
    if not dry_run:  # the newest month a tracked benchmark actually publishes (parse_workbook refuses a workbook with none)
        newest = max(p.period_start for p in book.observations)
        latest = Observation(ObservationId.month(newest.year, newest.month), published_at=None)  # a date is not an instant
        source_check_id = await _record_check(SourceCheck(SourceCheckState.SUCCESS, clock(), latest), engine)
    end = end or book.last_month
    if start > end:  # only reachable when --to was omitted; the range is never clamped
        raise BackfillError(f"--from is after the newest available World Bank month ({book.last_month:%Y-%m})")
    if start < book.first_month or end > book.last_month:
        raise BackfillError(f"Requested months must lie within the workbook ({book.first_month:%Y-%m} to {book.last_month:%Y-%m})")
    selected = [p for p in book.observations if start <= p.period_start <= end]
    months = (end.year - start.year) * 12 + end.month - start.month + 1
    result = {"months_requested": months, "selected": len(selected),
              "not_published": months * 2 - len(selected), "inserted": 0, "already_present": 0}
    if selected and not dry_run:  # the attempt is recorded BEFORE persistence starts, linked to this run's SUCCESS check
        attempt_id = await asyncio.to_thread(start_ingestion_attempt, OBSERVABILITY_DATASET_KEY, OBSERVABILITY_SOURCE_KEY,
                                             started_at=clock(), source_check_id=source_check_id, engine=engine)
        try:
            result["inserted"], result["already_present"] = await asyncio.to_thread(
                save_oil_observations, selected, publication_date=book.publication_date, source_url=url,
                retrieved_at=now, engine=engine)
        except OilConflictError:
            await _finish(attempt_id, clock, engine, IngestionOutcome.ERROR, STORE_CONFLICT)
            raise
        except Exception:
            await _finish(attempt_id, clock, engine, IngestionOutcome.ERROR, STORE_ERROR)
            raise
        await _finish(attempt_id, clock, engine, IngestionOutcome.SUCCESS)  # a no-op (all already present) is a success too
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.jobs.backfill_oil", description=__doc__.split("\n")[0])
    parser.add_argument("--from", dest="start", type=parse_month, required=True, metavar="YYYY-MM")
    parser.add_argument("--to", dest="end", type=parse_month, metavar="YYYY-MM", help="default: newest month in the workbook")
    parser.add_argument("--dry-run", action="store_true",
                        help="download, validate, parse and select the range; does not touch PostgreSQL, so it cannot detect conflicts with stored values")
    args = parser.parse_args(argv)
    try:
        result = asyncio.run(run_import(args.start, args.end, dry_run=args.dry_run))
    except (BackfillError, OilConflictError, WorldBankOilError) as exc:
        print(f"import failed: {exc}", file=sys.stderr)
        return 1
    except httpx.HTTPError as exc:
        print(f"import failed: World Bank request error ({type(exc).__name__})", file=sys.stderr)
        return 1
    except Exception as exc:  # database etc.; never print connection strings
        print(f"import failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(("dry-run " if args.dry_run else "") + " ".join(f"{k}={v}" for k, v in result.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
