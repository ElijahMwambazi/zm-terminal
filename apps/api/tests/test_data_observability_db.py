"""Migration 018 (market data observability ledger) and its store: guarded disposable PostgreSQL only; SYNTHETIC events, no network.

018 is installed in a reset `public` schema with a throwaway application role created and dropped by the test (SET zm.app_role), so the
real zm_terminal_app role and the normal database are never touched. Application-role privileges are covered in
test_application_role_privileges.py (full 001-018 install, where 015 runs before 018 and is then re-run)."""

import secrets
import re
import sys
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from disposable_db import reset_public
from test_application_role_privileges import drop_role, one
from app.services import data_observability as obs
from app.services.data_freshness import FreshnessContractError, Observation, ObservationId, SourceCheck, SourceCheckState
from app.services.data_observability import IngestionOutcome, IngestionTimestamps, ObservabilityConflictError, ObservabilityContractError

M018 = Path(__file__).parents[3] / "db/init/018_market_data_observability.sql"
UTC = timezone.utc
LUSAKA = timezone(timedelta(hours=2))
T0 = datetime(2030, 1, 3, 8, 0, tzinfo=UTC)
DS, SRC = "fx.usdzmw", "boz"
TABLES = ("market_data_observability_source_checks", "market_data_observability_ingestion_attempts",
          "market_data_observability_ingestion_results")
CHECK_VIOLATION = "23514"


def t(minutes):
    return T0 + timedelta(minutes=minutes)


@contextmanager
def observability_engine(database):
    url, admin = database
    role = "zm_t_mdo_" + secrets.token_hex(4)
    reset_public(admin)
    try:
        with admin.begin() as c:
            c.execute(text(f"CREATE ROLE {role} LOGIN"))
            c.execute(text(f"SET LOCAL zm.app_role = '{role}'"))
            c.execute(text(M018.read_text()))
        yield admin
    finally:
        reset_public(admin)
        drop_role(admin, role)


@pytest.fixture
def db(disposable_database):
    with observability_engine(disposable_database) as admin:
        yield admin


def raw_check(c, **over):
    row = {"dataset_key": DS, "source_key": SRC, "checked_at": T0, "state": "no_publication"}
    row.update(over)
    return c.execute(text(f"INSERT INTO market_data_observability_source_checks ({', '.join(row)}) "
                          f"VALUES ({', '.join(':' + k for k in row)}) RETURNING id"), row).scalar()


def rejected(db, sqlstate=CHECK_VIOLATION, **over):
    with pytest.raises(DBAPIError) as err:
        with db.begin() as c:
            raw_check(c, **over)
    assert err.value.orig.sqlstate == sqlstate, err.value.orig


def accepted(db, **over):
    with db.begin() as c:
        return raw_check(c, **over)


SUCCESS = {"state": "success"}
SHAPES = {
    "instant": {"observation_kind": "instant", "observation_instant": T0},
    "date": {"observation_kind": "date", "observation_date": date(2030, 1, 2)},
    "month": {"observation_kind": "month", "observation_year": 2029, "observation_subperiod": 12},
    "quarter": {"observation_kind": "quarter", "observation_year": 2029, "observation_subperiod": 4},
    "year": {"observation_kind": "year", "observation_year": 2029},
    "ordinal": {"observation_kind": "ordinal", "observation_ordinal": -(2**63), "observation_namespace": "release"},
}


# ------------------------------------------------------------------------------------------------------------ source-check shape
def test_migration_is_idempotent_and_creates_only_evidence_objects(db):
    with db.connect() as c:
        role = one(c, "SELECT DISTINCT grantee FROM information_schema.role_table_grants WHERE grantee LIKE 'zm\\_t\\_mdo\\_%'")
    with pytest.raises(DBAPIError, match="does not exist"):  # without a usable application role it fails closed
        with db.begin() as c:
            c.execute(text("SET LOCAL zm.app_role = 'zm_t_mdo_missing_role'"))
            c.execute(text(M018.read_text()))
    with db.begin() as c:
        c.execute(text(f"SET LOCAL zm.app_role = '{role}'"))
        c.execute(text(M018.read_text()))  # re-applied in place: no error, nothing duplicated
    with db.connect() as c:
        rels = {r[0]: r[1] for r in c.execute(text(
            "SELECT relname, relkind FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' "
            "AND relkind IN ('r','v','m','p')"))}
        assert rels == {**dict.fromkeys(TABLES, "r"), "market_data_observability_latest_source_checks": "v"}
        assert one(c, "SELECT COUNT(*) FROM pg_trigger WHERE NOT tgisinternal AND tgrelid::regclass::text LIKE 'market_data_observability_%'") == 6
        assert all(one(c, f"SELECT COUNT(*) FROM {table}") == 0 for table in TABLES)  # no seed rows
        columns = {r[0] for r in c.execute(text("SELECT column_name FROM information_schema.columns WHERE table_schema='public' "
                                                "AND table_name LIKE 'market_data_observability_%'"))}
        assert not any(word in col for col in columns for word in ("fresh", "stale", "status", "health", "message", "payload", "url"))


@pytest.mark.parametrize("kind", SHAPES)
def test_success_requires_and_accepts_each_valid_observation_shape(db, kind):
    assert accepted(db, **SUCCESS, **SHAPES[kind])
    assert accepted(db, **SUCCESS, **SHAPES[kind], observation_published_at=t(5))


def test_success_without_observation_or_with_error_code_is_rejected(db):
    rejected(db, **SUCCESS)
    rejected(db, **SUCCESS, **SHAPES["year"], error_code="network.timeout")


def test_no_publication_forbids_observation_and_error_code(db):
    assert accepted(db, state="no_publication")
    for column, value in (("observation_kind", "year"), ("observation_year", 2029), ("observation_instant", T0),
                          ("observation_date", date(2030, 1, 1)), ("observation_ordinal", 1), ("observation_namespace", "ns"),
                          ("observation_subperiod", 1), ("observation_published_at", T0), ("error_code", "network.timeout")):
        rejected(db, state="no_publication", **{column: value})


def test_error_requires_code_and_forbids_observation(db):
    assert accepted(db, state="error", error_code="network.timeout")
    rejected(db, state="error")
    rejected(db, state="error", error_code="network.timeout", **SHAPES["month"])
    rejected(db, state="error", error_code="network.timeout", observation_published_at=T0)


@pytest.mark.parametrize("state", ["never_checked", "NEVER_CHECKED", "update_missed", "stale", "fresh", "SUCCESS", ""])
def test_only_completed_check_states_can_be_stored(db, state):
    rejected(db, state=state)


def test_malformed_observation_shapes_are_rejected(db):
    bad = [
        {**SHAPES["instant"], "observation_date": date(2030, 1, 2)},
        {"observation_kind": "instant"},
        {**SHAPES["date"], "observation_year": 2030},
        {"observation_kind": "month", "observation_year": 2029},  # NULL subperiod must fail (a NULL CHECK would pass)
        {"observation_kind": "month", "observation_subperiod": 1},
        {**SHAPES["month"], "observation_subperiod": 13},
        {**SHAPES["month"], "observation_subperiod": 0},
        {**SHAPES["quarter"], "observation_subperiod": 5},
        {**SHAPES["quarter"], "observation_subperiod": 0},
        {**SHAPES["year"], "observation_subperiod": 1},
        {**SHAPES["year"], "observation_year": 0},
        {**SHAPES["year"], "observation_year": 10000},
        {**SHAPES["ordinal"], "observation_namespace": None},
        {**SHAPES["ordinal"], "observation_namespace": ""},
        {**SHAPES["ordinal"], "observation_namespace": "   "},
        {**SHAPES["ordinal"], "observation_year": 2029},
        {"observation_kind": "ordinal", "observation_namespace": "ns"},
        {**SHAPES["instant"], "observation_namespace": "ns"},
        {"observation_kind": "week", "observation_year": 2029},
        {"observation_kind": "INSTANT", "observation_instant": T0},
    ]
    for shape in bad:
        rejected(db, **SUCCESS, **shape)


def test_ordinal_uses_the_full_signed_64_bit_range(db):
    assert accepted(db, **SUCCESS, **{**SHAPES["ordinal"], "observation_ordinal": 2**63 - 1})
    rejected(db, "22003", **SUCCESS, **{**SHAPES["ordinal"], "observation_ordinal": 2**63})  # numeric_value_out_of_range


@pytest.mark.parametrize("key", ["", " boz", "BOZ", "Bank of Zambia", "https://boz.zm", "boz/rates", ".boz", "x" * 129])
def test_dataset_and_source_key_grammar_is_enforced(db, key):
    rejected(db, dataset_key=key)
    rejected(db, source_key=key)


@pytest.mark.parametrize("code", ["", "Network.Timeout", "network timeout", "network..x", "a" * 65, "Traceback: boom"])
def test_error_code_grammar_is_enforced(db, code):
    rejected(db, state="error", error_code=code)


# ------------------------------------------------------------------------------------------------------- store: latest source check
def check(minutes, state=SourceCheckState.NO_PUBLICATION, observation=None):
    return SourceCheck(state, t(minutes), observation)


def test_no_rows_reconstruct_never_checked(db):
    assert obs.fetch_latest_source_check(DS, SRC, engine=db) == SourceCheck(SourceCheckState.NEVER_CHECKED)
    obs.record_source_check("other.dataset", SRC, check(0), engine=db)
    obs.record_source_check(DS, "other_source", check(0), engine=db)
    assert obs.fetch_latest_source_check(DS, SRC, engine=db) == SourceCheck(SourceCheckState.NEVER_CHECKED)  # pairs never merge


def test_newer_checked_at_wins_and_a_later_inserted_older_event_does_not(db):
    newer = check(10, SourceCheckState.SUCCESS, Observation(ObservationId.day(date(2030, 1, 2))))
    obs.record_source_check(DS, SRC, check(0), engine=db)
    newer_id = obs.record_source_check(DS, SRC, newer, engine=db)
    late_id = obs.record_source_check(DS, SRC, check(5, SourceCheckState.ERROR), error_code="network.timeout", engine=db)
    assert late_id > newer_id
    assert obs.fetch_latest_source_check(DS, SRC, engine=db) == newer


def test_equal_checked_at_breaks_ties_by_ledger_id(db):
    first = check(0, SourceCheckState.ERROR)
    second = check(0, SourceCheckState.SUCCESS, Observation(ObservationId.year(2029)))
    obs.record_source_check(DS, SRC, first, error_code="network.timeout", engine=db)
    obs.record_source_check(DS, SRC, second, engine=db)
    assert obs.fetch_latest_source_check(DS, SRC, engine=db) == second
    same_instant_other_offset = SourceCheck(SourceCheckState.NO_PUBLICATION, T0.astimezone(LUSAKA))
    obs.record_source_check(DS, SRC, same_instant_other_offset, engine=db)
    assert obs.fetch_latest_source_check(DS, SRC, engine=db) == same_instant_other_offset


def test_the_view_orders_by_checked_at_then_id_per_pair(db):
    with db.begin() as c:
        raw_check(c, checked_at=t(10))
        raw_check(c, checked_at=t(0))
        a = raw_check(c, checked_at=t(10))
        b = raw_check(c, source_key="other", checked_at=t(-100))
        rows = c.execute(text("SELECT id, source_key FROM market_data_observability_latest_source_checks ORDER BY source_key")).all()
    assert rows == [(a, SRC), (b, "other")]


@pytest.mark.parametrize("observation", [
    Observation(ObservationId.instant(datetime(2030, 1, 3, 10, 0, 0, 999999, tzinfo=LUSAKA)), datetime(2030, 1, 3, 11, tzinfo=LUSAKA)),
    Observation(ObservationId.day(date(2030, 1, 2)), T0),
    Observation(ObservationId.month(2029, 12)),
    Observation(ObservationId.quarter(2029, 4), T0),
    Observation(ObservationId.year(9999)),
    Observation(ObservationId.ordinal("lusaka.release", 2**63 - 1), T0),
], ids=lambda o: o.identity.kind.value)
def test_every_identity_kind_survives_save_and_read(db, observation):
    recorded = check(0, SourceCheckState.SUCCESS, observation)
    obs.record_source_check(DS, SRC, recorded, engine=db)
    read = obs.fetch_latest_source_check(DS, SRC, engine=db)
    assert read == recorded and read.latest_observation.identity == observation.identity
    assert read.latest_observation.identity.compare(observation.identity) == 0
    if observation.observed_at:
        assert read.latest_observation.observed_at.tzinfo is UTC and read.latest_observation.observed_at == observation.observed_at


def test_round_trip_is_independent_of_the_session_timezone(db):
    observation = Observation(ObservationId.instant(T0), t(1))
    obs.record_source_check(DS, SRC, check(0, SourceCheckState.SUCCESS, observation), engine=db)
    with db.begin() as c:
        c.execute(text("SET TIME ZONE 'Pacific/Kiritimati'"))
        row = c.execute(text("SELECT * FROM market_data_observability_latest_source_checks")).mappings().one()
        assert obs.source_check_from_row(row).latest_observation == observation


def test_record_refuses_never_checked_and_bad_error_codes_without_writing(db):
    for call in (lambda: obs.record_source_check(DS, SRC, SourceCheck(SourceCheckState.NEVER_CHECKED), engine=db),
                 lambda: obs.record_source_check(DS, SRC, check(0, SourceCheckState.ERROR), engine=db),
                 lambda: obs.record_source_check(DS, SRC, check(0, SourceCheckState.ERROR), error_code="ConnectionError: x", engine=db)):
        with pytest.raises(ObservabilityContractError):
            call()
    with db.connect() as c:
        assert one(c, "SELECT COUNT(*) FROM market_data_observability_source_checks") == 0


# --------------------------------------------------------------------------------------------------------------- store: ingestion
def test_ingestion_lifecycle_with_and_without_a_source_check_link(db):
    check_id = obs.record_source_check(DS, SRC, check(0), engine=db)
    linked = obs.start_ingestion_attempt(DS, SRC, started_at=t(1), source_check_id=check_id, engine=db)
    unlinked = obs.start_ingestion_attempt(DS, SRC, started_at=t(2), engine=db)
    assert obs.finish_ingestion_attempt(linked, finished_at=t(3), outcome=IngestionOutcome.SUCCESS, engine=db) is True
    assert obs.finish_ingestion_attempt(unlinked, finished_at=t(4), outcome=IngestionOutcome.ERROR, error_code="store.conflict", engine=db)
    with db.connect() as c:
        rows = c.execute(text("SELECT a.id, a.source_check_id, r.outcome, r.error_code FROM market_data_observability_ingestion_attempts a "
                              "JOIN market_data_observability_ingestion_results r ON r.attempt_id=a.id ORDER BY a.id")).all()
    assert rows == [(linked, check_id, "success", None), (unlinked, None, "error", "store.conflict")]


def test_a_source_check_of_another_dataset_or_source_cannot_be_linked(db):
    check_id = obs.record_source_check(DS, SRC, check(0), engine=db)
    for dataset, source in (("other.dataset", SRC), (DS, "other_source")):
        with pytest.raises(IntegrityError):
            obs.start_ingestion_attempt(dataset, source, started_at=t(1), source_check_id=check_id, engine=db)
    with pytest.raises(IntegrityError):
        obs.start_ingestion_attempt(DS, SRC, started_at=t(1), source_check_id=check_id + 1000, engine=db)
    with db.connect() as c:
        assert one(c, "SELECT COUNT(*) FROM market_data_observability_ingestion_attempts") == 0


def test_terminal_error_requires_a_code_at_both_boundaries(db):
    attempt = obs.start_ingestion_attempt(DS, SRC, started_at=t(0), engine=db)
    with pytest.raises(ObservabilityContractError):
        obs.finish_ingestion_attempt(attempt, finished_at=t(1), outcome=IngestionOutcome.ERROR, engine=db)
    for outcome, code in (("error", None), ("success", "store.conflict"), ("timeout", None), ("error", "Store Failed")):
        with pytest.raises(IntegrityError):
            with db.begin() as c:
                c.execute(text("INSERT INTO market_data_observability_ingestion_results (attempt_id, attempt_started_at, finished_at, "
                               "outcome, error_code) VALUES (:a, :s, :f, :o, :e)"), {"a": attempt, "s": t(0), "f": t(1), "o": outcome, "e": code})


def test_a_result_cannot_finish_before_its_attempt_started(db):
    attempt = obs.start_ingestion_attempt(DS, SRC, started_at=t(10), engine=db)
    with pytest.raises(ObservabilityContractError):
        obs.finish_ingestion_attempt(attempt, finished_at=t(9), outcome=IngestionOutcome.SUCCESS, engine=db)
    with pytest.raises(IntegrityError):  # the database enforces it too: the copied start must match the attempt's real start
        with db.begin() as c:
            c.execute(text("INSERT INTO market_data_observability_ingestion_results (attempt_id, attempt_started_at, finished_at, outcome) "
                           "VALUES (:a, :s, :f, 'success')"), {"a": attempt, "s": t(0), "f": t(9)})
    with pytest.raises(IntegrityError):
        with db.begin() as c:
            c.execute(text("INSERT INTO market_data_observability_ingestion_results (attempt_id, attempt_started_at, finished_at, outcome) "
                           "VALUES (:a, :s, :f, 'success')"), {"a": attempt, "s": t(10), "f": t(9)})
    assert obs.finish_ingestion_attempt(attempt, finished_at=t(10), outcome=IngestionOutcome.SUCCESS, engine=db)  # equal is allowed


def test_one_terminal_result_per_attempt_identical_replay_is_a_no_op_and_a_conflict_fails_closed(db):
    attempt = obs.start_ingestion_attempt(DS, SRC, started_at=t(0), engine=db)
    assert obs.finish_ingestion_attempt(attempt, finished_at=t(1), outcome=IngestionOutcome.SUCCESS, engine=db) is True
    assert obs.finish_ingestion_attempt(attempt, finished_at=t(1).astimezone(LUSAKA), outcome=IngestionOutcome.SUCCESS, engine=db) is False
    for kwargs in ({"finished_at": t(1), "outcome": IngestionOutcome.ERROR, "error_code": "store.conflict"},
                   {"finished_at": t(2), "outcome": IngestionOutcome.SUCCESS}):
        with pytest.raises(ObservabilityConflictError):
            obs.finish_ingestion_attempt(attempt, engine=db, **kwargs)
    with pytest.raises(IntegrityError):  # the database allows one row per attempt whatever the caller does
        with db.begin() as c:
            c.execute(text("INSERT INTO market_data_observability_ingestion_results (attempt_id, attempt_started_at, finished_at, outcome, "
                           "error_code) VALUES (:a, :s, :f, 'error', 'store.conflict')"), {"a": attempt, "s": t(0), "f": t(1)})
    with db.connect() as c:
        assert c.execute(text("SELECT outcome, finished_at FROM market_data_observability_ingestion_results")).all() == [("success", t(1))]


def test_error_then_success_is_also_a_conflict(db):
    attempt = obs.start_ingestion_attempt(DS, SRC, started_at=t(0), engine=db)
    obs.finish_ingestion_attempt(attempt, finished_at=t(1), outcome=IngestionOutcome.ERROR, error_code="parse.invalid_layout", engine=db)
    assert obs.finish_ingestion_attempt(attempt, finished_at=t(1), outcome=IngestionOutcome.ERROR, error_code="parse.invalid_layout",
                                        engine=db) is False
    with pytest.raises(ObservabilityConflictError):
        obs.finish_ingestion_attempt(attempt, finished_at=t(1), outcome=IngestionOutcome.ERROR, error_code="network.timeout", engine=db)
    with pytest.raises(ObservabilityConflictError):
        obs.finish_ingestion_attempt(attempt, finished_at=t(1), outcome=IngestionOutcome.SUCCESS, engine=db)


def test_terminal_replay_compares_absolute_time_during_a_session_timezone_fold(db):
    ny = create_engine(db.url, connect_args={"options": "-c timezone=America/New_York"})
    try:
        start = datetime(2026, 11, 1, 5, 0, tzinfo=UTC)
        finish = datetime(2026, 11, 1, 6, 30, tzinfo=UTC)  # 01:30 fold=1, after the fall-back
        attempt = obs.start_ingestion_attempt(DS, SRC, started_at=start, engine=ny)
        assert obs.finish_ingestion_attempt(attempt, finished_at=finish, outcome=IngestionOutcome.SUCCESS, engine=ny) is True
        with ny.connect() as c:
            stored = one(c, "SELECT finished_at FROM market_data_observability_ingestion_results")
            assert stored.fold == 1 and stored.utcoffset() == -timedelta(hours=5)
            assert stored.astimezone(UTC) == finish
        assert obs.finish_ingestion_attempt(attempt, finished_at=finish, outcome=IngestionOutcome.SUCCESS, engine=ny) is False
        with pytest.raises(ObservabilityConflictError):  # same wall-clock 01:30, genuinely different absolute instant (fold=0)
            obs.finish_ingestion_attempt(attempt, finished_at=datetime(2026, 11, 1, 5, 30, tzinfo=UTC),
                                         outcome=IngestionOutcome.SUCCESS, engine=ny)
        with ny.connect() as c:
            assert one(c, "SELECT COUNT(*) FROM market_data_observability_ingestion_results") == 1
            assert one(c, "SELECT finished_at FROM market_data_observability_ingestion_results").astimezone(UTC) == finish
    finally:
        ny.dispose()


def test_finishing_an_unknown_attempt_fails(db):
    with pytest.raises(ObservabilityContractError):
        obs.finish_ingestion_attempt(4242, finished_at=t(1), outcome=IngestionOutcome.SUCCESS, engine=db)


# ------------------------------------------------------------------------------------------------------------- timestamp summary
def test_timestamps_track_last_attempt_and_last_success_separately(db):
    assert obs.fetch_ingestion_timestamps(DS, SRC, engine=db) == IngestionTimestamps(None, None)
    ok = obs.start_ingestion_attempt(DS, SRC, started_at=t(0), engine=db)
    assert obs.fetch_ingestion_timestamps(DS, SRC, engine=db) == IngestionTimestamps(t(0), None)  # an open attempt is not a success
    obs.finish_ingestion_attempt(ok, finished_at=t(5), outcome=IngestionOutcome.SUCCESS, engine=db)
    failed = obs.start_ingestion_attempt(DS, SRC, started_at=t(10), engine=db)
    obs.finish_ingestion_attempt(failed, finished_at=t(11), outcome=IngestionOutcome.ERROR, error_code="network.timeout", engine=db)
    assert obs.fetch_ingestion_timestamps(DS, SRC, engine=db) == IngestionTimestamps(t(10), t(5))  # failure keeps the earlier success
    obs.start_ingestion_attempt(DS, SRC, started_at=t(20), engine=db)  # open, never finished
    assert obs.fetch_ingestion_timestamps(DS, SRC, engine=db) == IngestionTimestamps(t(20), t(5))
    obs.start_ingestion_attempt("other.dataset", SRC, started_at=t(30), engine=db)
    other = obs.start_ingestion_attempt(DS, "other_source", started_at=t(30), engine=db)
    obs.finish_ingestion_attempt(other, finished_at=t(31), outcome=IngestionOutcome.SUCCESS, engine=db)
    ts = obs.fetch_ingestion_timestamps(DS, SRC, engine=db)
    assert ts == IngestionTimestamps(t(20), t(5)) and ts.last_attempt_at.tzinfo is UTC and ts.last_success_at.tzinfo is UTC


def test_latest_success_is_by_finish_time_not_by_attempt_order(db):
    early = obs.start_ingestion_attempt(DS, SRC, started_at=t(0), engine=db)
    late = obs.start_ingestion_attempt(DS, SRC, started_at=t(1), engine=db)
    obs.finish_ingestion_attempt(late, finished_at=t(2), outcome=IngestionOutcome.SUCCESS, engine=db)
    obs.finish_ingestion_attempt(early, finished_at=t(9), outcome=IngestionOutcome.SUCCESS, engine=db)
    assert obs.fetch_ingestion_timestamps(DS, SRC, engine=db) == IngestionTimestamps(t(1), t(9))


# ----------------------------------------------------------------------------------------------------------------------- immutability
def seeded(db):
    check_id = obs.record_source_check(DS, SRC, check(0), engine=db)
    attempt = obs.start_ingestion_attempt(DS, SRC, started_at=t(1), source_check_id=check_id, engine=db)
    obs.finish_ingestion_attempt(attempt, finished_at=t(2), outcome=IngestionOutcome.SUCCESS, engine=db)


@pytest.mark.parametrize("statement", [
    "UPDATE market_data_observability_source_checks SET state='error', error_code='x'",
    "UPDATE market_data_observability_source_checks SET checked_at=checked_at",
    "UPDATE market_data_observability_ingestion_attempts SET started_at=started_at",
    "UPDATE market_data_observability_ingestion_results SET outcome='error', error_code='x'",
    "DELETE FROM market_data_observability_ingestion_results",
    "DELETE FROM market_data_observability_ingestion_attempts",
    "DELETE FROM market_data_observability_source_checks",
    "TRUNCATE market_data_observability_ingestion_results",
    "TRUNCATE market_data_observability_source_checks CASCADE",
    "TRUNCATE market_data_observability_ingestion_attempts, market_data_observability_ingestion_results",
])
def test_evidence_is_insert_only_even_for_the_admin_role(db, statement):
    seeded(db)
    with pytest.raises(DBAPIError) as err:
        with db.begin() as c:
            c.execute(text(statement))
    assert err.value.orig.sqlstate == "23000" and "insert-only" in str(err.value.orig)
    with db.connect() as c:
        assert [one(c, f"SELECT COUNT(*) FROM {table}") for table in TABLES] == [1, 1, 1]


# ------------------------------------------------------------------------------------------------------ temporal domain (raw SQL)
TEMPORAL_COLUMNS = [
    (TABLES[0], "checked_at"), (TABLES[0], "observation_instant"), (TABLES[0], "observation_date"),
    (TABLES[0], "observation_published_at"), (TABLES[0], "recorded_at"),
    (TABLES[1], "started_at"), (TABLES[1], "recorded_at"),
    (TABLES[2], "attempt_started_at"), (TABLES[2], "finished_at"), (TABLES[2], "recorded_at"),
]


def raw_temporal(c, table, column, expression, *, boundary=False):
    """Bypass all adapter validation. Expressions are fixed test literals, never source input."""
    fixed = "TIMESTAMPTZ '2030-01-03 08:00:00+00'"
    if table == TABLES[0]:
        values = {"dataset_key": "'temporal.test'", "source_key": "'test'", "checked_at": fixed, "state": "'no_publication'"}
        if column in ("observation_instant", "observation_date", "observation_published_at"):
            values.update(state="'success'", observation_kind="'year'", observation_year="2029")
            if column != "observation_published_at":
                values.pop("observation_year")
                values["observation_kind"] = "'instant'" if column == "observation_instant" else "'date'"
    elif table == TABLES[1]:
        values = {"dataset_key": "'temporal.test'", "source_key": "'test'", "started_at": fixed}
    else:
        start = expression if boundary and column in ("attempt_started_at", "finished_at") else fixed
        attempt = one(c, f"INSERT INTO {TABLES[1]} (dataset_key, source_key, started_at) VALUES ('temporal.test','test',{start}) RETURNING id")
        values = {"attempt_id": str(attempt), "attempt_started_at": start, "finished_at": start, "outcome": "'success'"}
    values[column] = expression
    key = "attempt_id" if table == TABLES[2] else "id"
    event = one(c, f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join(values.values())}) RETURNING {key}")
    return event, key


@pytest.mark.parametrize("table,column", TEMPORAL_COLUMNS)
def test_every_temporal_column_rejects_infinite_and_out_of_python_range_values(db, table, column):
    kind = "DATE" if column == "observation_date" else "TIMESTAMPTZ"
    bad = ("infinity", "-infinity", "10000-01-01", "0001-01-01 BC") if kind == "DATE" else (
        "infinity", "-infinity", "10000-01-01 00:00:00+00", "0001-01-01 00:00:00+00 BC",
    )
    for value in bad:
        with pytest.raises(IntegrityError) as err:
            with db.begin() as c:
                raw_temporal(c, table, column, f"{kind} '{value}'")
        assert err.value.orig.sqlstate == CHECK_VIOLATION
    if kind == "TIMESTAMPTZ":
        # These local years look representable, but their absolute UTC instants fall outside the contract.
        for value in ("0001-01-01 00:00:00+01", "9999-12-31 23:59:59.999999-01"):
            with pytest.raises(IntegrityError):
                with db.begin() as c:
                    raw_temporal(c, table, column, f"TIMESTAMPTZ '{value}'")


@pytest.mark.parametrize("table,column", TEMPORAL_COLUMNS)
def test_every_temporal_column_accepts_exact_python_boundaries(db, table, column):
    is_date = column == "observation_date"
    bounds = (("DATE '0001-01-01'", date.min), ("DATE '9999-12-31'", date.max)) if is_date else (
        ("TIMESTAMPTZ '0001-01-01 00:00:00+00'", datetime.min.replace(tzinfo=UTC)),
        ("TIMESTAMPTZ '9999-12-31 23:59:59.999999+00'", datetime.max.replace(tzinfo=UTC)),
    )
    for expression, expected in bounds:
        with db.begin() as c:
            c.execute(text("SET LOCAL TIME ZONE 'UTC'"))
            event, key = raw_temporal(c, table, column, expression, boundary=True)
            assert one(c, f"SELECT {column} FROM {table} WHERE {key}=:event", event=event) == expected


@pytest.mark.parametrize("zone,boundary", [
    ("America/New_York", datetime.min.replace(tzinfo=UTC)),
    ("Africa/Lusaka", datetime.max.replace(tzinfo=UTC)),
])
def test_adapter_reads_extreme_utc_instants_without_overflowing_the_session_calendar(db, zone, boundary):
    local = create_engine(db.url, connect_args={"options": f"-c timezone={zone}"})
    try:
        recorded = SourceCheck(SourceCheckState.SUCCESS, boundary, Observation(ObservationId.instant(boundary), boundary))
        obs.record_source_check(DS, SRC, recorded, engine=local)
        assert obs.fetch_latest_source_check(DS, SRC, engine=local) == recorded
        attempt = obs.start_ingestion_attempt(DS, SRC, started_at=boundary, engine=local)
        assert obs.finish_ingestion_attempt(attempt, finished_at=boundary, outcome=IngestionOutcome.SUCCESS, engine=local)
        assert obs.finish_ingestion_attempt(attempt, finished_at=boundary, outcome=IngestionOutcome.SUCCESS, engine=local) is False
        assert obs.fetch_ingestion_timestamps(DS, SRC, engine=local) == IngestionTimestamps(boundary, boundary)
        with local.connect() as c:
            assert one(c, "SHOW TIME ZONE") == zone  # SET LOCAL did not alter the caller's session setting
    finally:
        local.dispose()


# ----------------------------------------------------------------------------------------------- namespace parity (complete set)
PYTHON_WHITESPACE = tuple(chr(code) for code in range(sys.maxunicode + 1) if chr(code).strip() == "")


@pytest.mark.parametrize("namespace", PYTHON_WHITESPACE + ("".join(PYTHON_WHITESPACE),), ids=ascii)
def test_sql_namespace_blankness_matches_python_for_every_whitespace_character(db, namespace):
    with pytest.raises(FreshnessContractError):
        ObservationId.ordinal(namespace, 1)
    rejected(db, **SUCCESS, **{**SHAPES["ordinal"], "observation_namespace": namespace})


@pytest.mark.parametrize("namespace", ["café", "发布.版本", "\u00a0发布\u3000", "\u200b"])
def test_non_ascii_and_non_whitespace_namespace_text_is_preserved(db, namespace):
    identity = ObservationId.ordinal(namespace, 1)
    obs.record_source_check(DS, SRC, check(0, SourceCheckState.SUCCESS, Observation(identity)), engine=db)
    assert obs.fetch_latest_source_check(DS, SRC, engine=db).latest_observation.identity == identity


# -------------------------------------------------------------------------------------------------------- existing-018 convergence
def test_rerun_retrofits_original_018_checks_without_rebuilding_or_deleting_evidence(db):
    seeded(db)
    with db.begin() as c:
        role = one(c, "SELECT DISTINCT grantee FROM information_schema.role_table_grants WHERE grantee LIKE 'zm\\_t\\_mdo\\_%'")
        before = {table: c.execute(text(f"SELECT * FROM {table} ORDER BY 1")).all() for table in TABLES}
        # Reconstruct the original 018's constraint shape: no temporal domain checks and the locale-based namespace regex.
        domains = c.execute(text("SELECT conrelid::regclass::text, conname FROM pg_constraint WHERE connamespace='public'::regnamespace "
                                 "AND conname LIKE 'mdo_%_domain'")).all()
        assert len(domains) == len(TEMPORAL_COLUMNS)
        for table, name in domains:
            c.execute(text(f'ALTER TABLE {table} DROP CONSTRAINT "{name}"'))
        shape = one(c, "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname='mdo_source_checks_observation_shape'")
        original_shape = re.sub(r"(?:public\.)?market_data_observability_namespace_nonblank\(observation_namespace\)",
                                "(observation_namespace ~ '[^[:space:]]')", shape)
        assert original_shape != shape
        c.execute(text(f"ALTER TABLE {TABLES[0]} DROP CONSTRAINT mdo_source_checks_observation_shape, "
                       f"ADD CONSTRAINT mdo_source_checks_observation_shape {original_shape}"))
        c.execute(text("DROP FUNCTION market_data_observability_namespace_nonblank(TEXT)"))
        with c.begin_nested() as savepoint:
            raw_temporal(c, TABLES[0], "checked_at", "TIMESTAMPTZ 'infinity'")
            raw_check(c, **SUCCESS, **{**SHAPES["ordinal"], "observation_namespace": "\u00a0"})
            savepoint.rollback()  # establish old acceptance without retaining invalid evidence
        c.execute(text(f"SET LOCAL zm.app_role = '{role}'"))
        c.execute(text(M018.read_text()))
        c.execute(text(M018.read_text()))  # idempotent after convergence too
        assert all(valid for valid, in c.execute(text("SELECT convalidated FROM pg_constraint WHERE connamespace='public'::regnamespace "
                                                      "AND conname LIKE 'mdo_%_domain'")))
        assert one(c, "SELECT COUNT(*) FROM pg_constraint WHERE connamespace='public'::regnamespace AND conname LIKE 'mdo_%_domain'") == 10
        assert {table: c.execute(text(f"SELECT * FROM {table} ORDER BY 1")).all() for table in TABLES} == before
    with pytest.raises(IntegrityError):
        with db.begin() as c:
            raw_temporal(c, TABLES[0], "checked_at", "TIMESTAMPTZ 'infinity'")
    rejected(db, **SUCCESS, **{**SHAPES["ordinal"], "observation_namespace": "\u00a0"})


def test_invalid_historical_evidence_fails_convergence_without_deleting_it(db):
    with db.begin() as c:
        role = one(c, "SELECT DISTINCT grantee FROM information_schema.role_table_grants WHERE grantee LIKE 'zm\\_t\\_mdo\\_%'")
        c.execute(text(f"ALTER TABLE {TABLES[0]} DROP CONSTRAINT mdo_checks_observation_date_domain"))
        raw_temporal(c, TABLES[0], "observation_date", "DATE '10000-01-01'")
    with pytest.raises(IntegrityError):
        with db.begin() as c:
            c.execute(text(f"SET LOCAL zm.app_role = '{role}'"))
            c.execute(text(M018.read_text()))
    with db.connect() as c:
        assert one(c, f"SELECT COUNT(*) FROM {TABLES[0]}") == 1
        assert one(c, f"SELECT observation_date::text FROM {TABLES[0]}") == "10000-01-01"
