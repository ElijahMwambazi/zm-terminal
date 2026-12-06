"""Manual, bounded import of the monthly IMF Copper benchmark (PCPS series G001.PCOPP.USD.M).

    python -m app.jobs.backfill_copper --from 1992-01 [--to 2026-10] [--dry-run]

Makes exactly one request to the IMF SDMX API (no key, no bulk dataset download), parses the series strictly, then stores the
requested months in one atomic transaction. Months the source does not publish are never invented (they are counted as
not_published). Prints counts only; no raw response or price series is stored or logged.

Revisions: the source history may be revisable. The importer never overwrites a stored month: if a stored month differs from
the published value the whole import stops and names the month (never a price); nothing is written. Narrow `--from` past the
conflicting month to keep importing newer months. Revision reconciliation is deferred.

--dry-run validates the request, the parser and the range selection but does not query or write PostgreSQL, so it cannot
detect conflicts against values already stored, and it records no observability evidence.

Observability (non-dry-run only; docs/design/market-data-observability.md, "First producer: IMF Copper"): this job is the first
producer of the market data observability ledger, under the stable pair (copper.monthly, imf.pcps). The single request returns the
complete IMF series, so after strict parsing the job knows the source's actual latest month. Write order, each its own transaction:
  source check (SUCCESS with the source's latest month, or ERROR source.http_error / source.invalid_response)
  -> ingestion attempt linked to that check (only when months are selected) -> Copper store -> terminal result
     (success, including a no-op; or error store.conflict / store.error).
A range error found after a successful check keeps the SUCCESS check and starts no attempt. A ledger failure fails the job closed: if
the terminal result cannot be recorded, the Copper rows may already be committed and the attempt stays open (truthful evidence); a
rerun records a new check and attempt, finds the rows already present and finishes SUCCESS. No ids are printed.

Local/internal use: public display, API redistribution and commercial use of IMF Copper data remain review_required.
"""

import argparse
import asyncio
import re
import sys
from collections.abc import Callable
from datetime import date, datetime, timezone

import httpx

from app.services.copper_store import CopperConflictError, save_copper_months
from app.services.data_freshness import Observation, ObservationId, SourceCheck, SourceCheckState
from app.services.data_observability import (IngestionOutcome, finish_ingestion_attempt, record_source_check,
                                             start_ingestion_attempt)
from app.services.imf_pcps import IMF_COPPER_URL, ImfCopperError, fetch_copper_payload, new_client, parse_copper_series

_MONTH = re.compile(r"([0-9]{4})-(0[1-9]|1[0-2])")

# Observability persistence identity (stable; part of the ledger contract, never derived from the requested range).
OBSERVABILITY_DATASET_KEY = "copper.monthly"
OBSERVABILITY_SOURCE_KEY = "imf.pcps"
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
    try:
        return date(int(match.group(1)), int(match.group(2)), 1)
    except ValueError as exc:  # year 0000 or month 00/13: a calendar error, not a traceback
        raise argparse.ArgumentTypeError("expected a valid calendar month YYYY-MM") from exc


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


async def _record_check(check: SourceCheck, engine, error_code: str | None = None) -> int:
    return await asyncio.to_thread(record_source_check, OBSERVABILITY_DATASET_KEY, OBSERVABILITY_SOURCE_KEY, check,
                                   error_code=error_code, engine=engine)


async def _finish(attempt_id: int, clock: Callable[[], datetime], engine, outcome: IngestionOutcome,
                  error_code: str | None = None) -> None:
    await asyncio.to_thread(finish_ingestion_attempt, attempt_id, finished_at=clock(), outcome=outcome, error_code=error_code,
                            engine=engine)


async def run_import(
    start: date, end: date | None, *, dry_run: bool = False, client: httpx.AsyncClient | None = None, engine=None,
    now: datetime | None = None, clock: Callable[[], datetime] | None = None,
) -> dict[str, int]:
    """`now` is the retrieval time stored with Copper rows (unchanged). `clock` gives the observability event times (checked_at,
    started_at, finished_at), read when each event happens; it defaults to the system UTC clock, or to the fixed `now` when only
    `now` was supplied (deterministic legacy calls). A dry run reads no clock for events and touches no database."""
    if clock is None:
        clock = (lambda: now) if now is not None else _utc_now
    now = now or _utc_now()
    if end is not None and start > end:
        raise BackfillError("--from must not be after --to")  # explicit range: no request needed to reject it, no check happened
    try:
        if client is None:
            async with new_client() as owned:
                payload = await fetch_copper_payload(owned)
        else:
            payload = await fetch_copper_payload(client)
        months = parse_copper_series(payload)
    except httpx.HTTPError:
        if not dry_run:
            await _record_check(SourceCheck(SourceCheckState.ERROR, clock()), engine, SOURCE_HTTP_ERROR)
        raise
    except ImfCopperError:
        if not dry_run:
            await _record_check(SourceCheck(SourceCheckState.ERROR, clock()), engine, SOURCE_INVALID_RESPONSE)
        raise
    first, last = months[0].period_start, months[-1].period_start
    source_check_id = None
    if not dry_run:  # the check completed only now: the response passed strict parsing. The source's latest month, not the range.
        latest = Observation(ObservationId.month(last.year, last.month), published_at=None)  # no trusted publication time exists
        source_check_id = await _record_check(SourceCheck(SourceCheckState.SUCCESS, clock(), latest), engine)
    end = end or last
    if start > end:  # only reachable when --to was omitted; the range is never clamped
        raise BackfillError(f"--from is after the newest available IMF month ({last:%Y-%m})")
    if start < first or end > last:
        raise BackfillError(f"Requested months must lie within the IMF series ({first:%Y-%m} to {last:%Y-%m})")
    selected = [m for m in months if start <= m.period_start <= end]
    requested = (end.year - start.year) * 12 + end.month - start.month + 1
    result = {"months_requested": requested, "selected": len(selected), "not_published": requested - len(selected),
              "inserted": 0, "already_present": 0}
    if selected and not dry_run:  # the attempt is recorded BEFORE persistence starts, linked to this run's SUCCESS check
        attempt_id = await asyncio.to_thread(start_ingestion_attempt, OBSERVABILITY_DATASET_KEY, OBSERVABILITY_SOURCE_KEY,
                                             started_at=clock(), source_check_id=source_check_id, engine=engine)
        try:
            result["inserted"], result["already_present"] = await asyncio.to_thread(
                save_copper_months, selected, source_url=IMF_COPPER_URL, retrieved_at=now, engine=engine)
        except CopperConflictError:
            await _finish(attempt_id, clock, engine, IngestionOutcome.ERROR, STORE_CONFLICT)
            raise
        except Exception:
            await _finish(attempt_id, clock, engine, IngestionOutcome.ERROR, STORE_ERROR)
            raise
        await _finish(attempt_id, clock, engine, IngestionOutcome.SUCCESS)  # a no-op (all already present) is a success too
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.jobs.backfill_copper", description=__doc__.split("\n")[0])
    parser.add_argument("--from", dest="start", type=parse_month, required=True, metavar="YYYY-MM")
    parser.add_argument("--to", dest="end", type=parse_month, metavar="YYYY-MM", help="default: the newest month the IMF publishes")
    parser.add_argument("--dry-run", action="store_true",
                        help="request, validate, parse and select the range; does not touch PostgreSQL, so it cannot detect conflicts with stored values")
    args = parser.parse_args(argv)
    try:
        result = asyncio.run(run_import(args.start, args.end, dry_run=args.dry_run))
    except (BackfillError, CopperConflictError, ImfCopperError) as exc:
        print(f"import failed: {exc}", file=sys.stderr)
        return 1
    except httpx.HTTPError as exc:
        print(f"import failed: IMF request error ({type(exc).__name__})", file=sys.stderr)
        return 1
    except Exception as exc:  # database etc.; never print connection strings
        print(f"import failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(("dry-run " if args.dry_run else "") + " ".join(f"{k}={v}" for k, v in result.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
