"""Manual, bounded import of completed daily BTC/USD candles from the Bitstamp public API.

    python -m app.jobs.backfill_btc [--from YYYY-MM-DD] [--to YYYY-MM-DD] [--dry-run]

Pages forward with start + limit (<= 1000 candles per request, exclude_current_candle=true, about 1 s between pages; never
`end`), validates every candle strictly, then stores the selected candles in one atomic transaction. Zero-volume candles
are stored exactly as published; days Bitstamp does not return are never invented. Prints counts only; no raw payload,
candle value or file is written or logged.

--from is an operational start (default 2011-08-17: Bitstamp answers an earlier `start` with an empty list), not a claim
about when the market began; whatever the API publishes is what is stored. An already-stored candle with different values
is a conflict: the whole import stops and nothing is written. --dry-run validates and counts without touching PostgreSQL,
so it cannot detect conflicts with stored values.

Observability (non-dry-run only; docs/design/market-data-observability.md, "Second producer: Bitstamp BTC/USD daily"): this job
records evidence in the market data observability ledger under the stable pair (btc.usd.daily, bitstamp.ohlc). A successful paginated
fetch has reached the newest completed UTC day for `now` (the loop only ends past it, and a current candle is refused), so its last
candle is the source's latest completed daily observation; --to only narrows what is stored, never what the check records. Order,
each its own transaction: source check (SUCCESS after every page validated, or ERROR source.http_error / source.invalid_response)
-> ingestion attempt linked to that check (only when candles are selected) -> BTC store -> terminal result (success, including a
no-op; or error store.conflict / store.error). A start after the newest completed day makes no request, so nothing is recorded.
Ledger failures fail the job closed; a failed terminal result leaves the attempt open (the rows may be committed). No ids are
printed. The live ticker records nothing.

The importer does not prove that every interior day exists (it enforces ascending, non-overlapping pages and fails closed on an
empty page before the newest completed UTC day). Shortly after UTC midnight Bitstamp may not yet expose yesterday's candle; the
run then fails (nothing is written) and can simply be repeated later.
"""

import argparse
import asyncio
import re
import sys
from collections.abc import Callable
from datetime import date, datetime, timezone

import httpx

from app.services.bitstamp_btc import BitstampError, fetch_daily_candles
from app.services.btc_store import BtcConflictError, save_daily_candles
from app.services.data_freshness import Observation, ObservationId, SourceCheck, SourceCheckState
from app.services.data_observability import (IngestionOutcome, finish_ingestion_attempt, record_source_check,
                                             start_ingestion_attempt)

DEFAULT_START = date(2011, 8, 17)
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

# Observability persistence identity (stable; part of the ledger contract, never derived from the requested range).
OBSERVABILITY_DATASET_KEY = "btc.usd.daily"
OBSERVABILITY_SOURCE_KEY = "bitstamp.ohlc"
# The bounded error vocabulary of this producer. Never exception text.
SOURCE_HTTP_ERROR = "source.http_error"
SOURCE_INVALID_RESPONSE = "source.invalid_response"
STORE_CONFLICT = "store.conflict"
STORE_ERROR = "store.error"


class BackfillError(Exception):
    pass


def parse_date(text: str) -> date:
    if not _DATE.fullmatch(text):
        raise argparse.ArgumentTypeError("expected YYYY-MM-DD")
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("not a valid calendar date") from exc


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
    now: datetime | None = None, delay: float | None = None, clock: Callable[[], datetime] | None = None,
) -> dict[str, object]:
    """`now` keeps its meaning: it defines the newest completed UTC day and is the retrieved_at stored with candles. `clock` gives
    the observability event times (checked_at, started_at, finished_at), read when each event happens; it defaults to the system
    UTC clock, or to the fixed `now` when only `now` was supplied (deterministic legacy calls). A dry run touches no database."""
    if clock is None:
        clock = (lambda: now) if now is not None else _utc_now
    now = now or _utc_now()
    if end is not None and start > end:
        raise BackfillError("--from must not be after --to")  # no request, no source check
    kwargs = {} if delay is None else {"delay": delay}
    try:
        if client is None:
            async with httpx.AsyncClient() as owned:
                candles, pages = await fetch_daily_candles(start, client=owned, now=now, **kwargs)
        else:
            candles, pages = await fetch_daily_candles(start, client=client, now=now, **kwargs)
    except httpx.HTTPError:
        if not dry_run:
            await _record_check(SourceCheck(SourceCheckState.ERROR, clock()), engine, SOURCE_HTTP_ERROR)
        raise
    except BitstampError:
        if not dry_run:
            await _record_check(SourceCheck(SourceCheckState.ERROR, clock()), engine, SOURCE_INVALID_RESPONSE)
        raise
    source_check_id = None
    if candles and not dry_run:  # every page passed; pages == 0 means no request was made, so no check happened
        latest = Observation(ObservationId.day(candles[-1].candle_open_at.date()), published_at=None)  # the source's, not --to
        source_check_id = await _record_check(SourceCheck(SourceCheckState.SUCCESS, clock(), latest), engine)
    selected = [c for c in candles if end is None or c.candle_open_at.date() <= end]
    result: dict[str, object] = {
        "pages": pages, "candles": len(selected), "zero_volume": sum(1 for c in selected if c.volume_btc == 0),
        "first": selected[0].candle_open_at.date().isoformat() if selected else None,
        "last": selected[-1].candle_open_at.date().isoformat() if selected else None,
        "inserted": 0, "already_present": 0,
    }
    if selected and not dry_run:  # the attempt is recorded BEFORE persistence starts, linked to this run's SUCCESS check
        attempt_id = await asyncio.to_thread(start_ingestion_attempt, OBSERVABILITY_DATASET_KEY, OBSERVABILITY_SOURCE_KEY,
                                             started_at=clock(), source_check_id=source_check_id, engine=engine)
        try:
            result["inserted"], result["already_present"] = await asyncio.to_thread(
                save_daily_candles, selected, retrieved_at=now, engine=engine)
        except BtcConflictError:
            await _finish(attempt_id, clock, engine, IngestionOutcome.ERROR, STORE_CONFLICT)
            raise
        except Exception:
            await _finish(attempt_id, clock, engine, IngestionOutcome.ERROR, STORE_ERROR)
            raise
        await _finish(attempt_id, clock, engine, IngestionOutcome.SUCCESS)  # a no-op (all already present) is a success too
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.jobs.backfill_btc", description=__doc__.split("\n")[0])
    parser.add_argument("--from", dest="start", type=parse_date, default=DEFAULT_START, metavar="YYYY-MM-DD")
    parser.add_argument("--to", dest="end", type=parse_date, metavar="YYYY-MM-DD", help="default: the newest completed candle")
    parser.add_argument("--dry-run", action="store_true", help="fetch and validate only; does not touch PostgreSQL")
    args = parser.parse_args(argv)
    try:
        result = asyncio.run(run_import(args.start, args.end, dry_run=args.dry_run))
    except (BackfillError, BtcConflictError, BitstampError) as exc:
        print(f"import failed: {exc}", file=sys.stderr)
        return 1
    except httpx.HTTPError as exc:
        print(f"import failed: Bitstamp request error ({type(exc).__name__})", file=sys.stderr)
        return 1
    except Exception as exc:  # database etc.; never print connection strings
        print(f"import failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(("dry-run " if args.dry_run else "") + " ".join(f"{k}={v}" for k, v in result.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
