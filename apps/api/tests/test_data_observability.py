"""Offline unit tests for the observability ledger adapter (no database, no network): validation and the Observation <-> column mapping."""

import ast
import re
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.services import data_observability as obs
from app.services.data_freshness import FreshnessContractError, IdentityKind, Observation, ObservationId, SourceCheck, SourceCheckState
from app.services.data_observability import (IngestionOutcome, ObservabilityContractError, decode_observation, encode_observation,
                                             ingestion_result_row, source_check_from_row, source_check_row, validate_error_code,
                                             validate_key)

UTC = timezone.utc
T = datetime(2030, 1, 3, 8, 0, tzinfo=UTC)
LUSAKA = timezone(timedelta(hours=2))

ALL_KINDS = [
    Observation(ObservationId.instant(datetime(2030, 1, 2, 23, 59, 59, 123456, tzinfo=UTC)), T),
    Observation(ObservationId.day(date(2030, 1, 2))),
    Observation(ObservationId.month(2029, 12), T),
    Observation(ObservationId.quarter(2029, 4)),
    Observation(ObservationId.year(2029), T),
    Observation(ObservationId.ordinal("lusaka.cpi.release", -(2**63))),
]


# ------------------------------------------------------------------------------------------------------------------------- keys
@pytest.mark.parametrize("key", ["boz", "fx.usdzmw", "oil.brent.monthly", "world_bank_pink_sheet", "a", "0", "a-b_c.d", "x" * 128])
def test_valid_keys(key):
    assert validate_key(key) == key


@pytest.mark.parametrize("key", ["", " ", "boz ", " boz", "fx usdzmw", "FX.USDZMW", "Bank of Zambia", ".boz", "-boz", "_boz",
                                 "https://boz.zm/rates", "boz/rates", "boz:rates", "x" * 129, "bóz", "boz\n", "boz\t", None, 5, b"boz"])
def test_invalid_keys(key):
    with pytest.raises(ObservabilityContractError):
        validate_key(key)


# ------------------------------------------------------------------------------------------------------------------ error codes
@pytest.mark.parametrize("code", ["network.timeout", "source.http_error", "parse.invalid_layout", "store.conflict", "timeout", "a1.b2_c",
                                  "a" * 64])
def test_valid_error_codes(code):
    assert validate_error_code(code) == code


@pytest.mark.parametrize("code", ["", "Network.Timeout", "network..timeout", ".timeout", "timeout.", "1network", "network.1x",
                                  "network timeout", "network-timeout", "a" * 65, "Traceback (most recent call last)",
                                  "https://x.test", "connection refused: host=db password=x", "<html>", '{"error": 1}', None, 3])
def test_invalid_error_codes(code):
    with pytest.raises(ObservabilityContractError):
        validate_error_code(code)


# ---------------------------------------------------------------------------------------------------------------- observation map
@pytest.mark.parametrize("observation", ALL_KINDS, ids=lambda o: o.identity.kind.value)
def test_every_identity_kind_round_trips_exactly(observation):
    row = encode_observation(observation)
    assert set(row) == set(obs.OBSERVATION_COLUMNS)
    assert decode_observation(row) == observation
    populated = {c for c, v in row.items() if v is not None} - {"observation_kind", "observation_published_at"}
    assert populated == set(obs._KEY_COLUMNS[observation.identity.kind]) | ({"observation_namespace"} if observation.identity.namespace else set())


def test_the_mapping_covers_exactly_the_contract_identity_kinds():
    assert set(obs._KEY_COLUMNS) == set(IdentityKind)


def test_encoded_shapes_are_typed_not_flattened_strings():
    assert encode_observation(Observation(ObservationId.month(2029, 12)))["observation_year"] == 2029
    assert encode_observation(Observation(ObservationId.month(2029, 12)))["observation_subperiod"] == 12
    assert encode_observation(Observation(ObservationId.quarter(2029, 4)))["observation_subperiod"] == 4
    assert encode_observation(Observation(ObservationId.day(date(2030, 1, 2))))["observation_date"] == date(2030, 1, 2)
    row = encode_observation(Observation(ObservationId.ordinal("ns", 2**63 - 1)))
    assert (row["observation_ordinal"], row["observation_namespace"]) == (2**63 - 1, "ns")


def test_instants_are_absolute_utc_whatever_offset_they_were_given_in():
    lusaka = Observation(ObservationId.instant(datetime(2030, 1, 3, 10, 0, tzinfo=LUSAKA)), datetime(2030, 1, 3, 11, 0, tzinfo=LUSAKA))
    row = encode_observation(lusaka)
    assert row["observation_instant"] == T and row["observation_instant"].tzinfo is UTC
    assert row["observation_published_at"].tzinfo is UTC
    decoded = decode_observation({**row, "observation_instant": row["observation_instant"].astimezone(LUSAKA)})  # as a driver may return it
    assert decoded == lusaka and decoded.identity == ObservationId.instant(T) and decoded.identity.key[0].tzinfo is UTC


def test_dst_fold_instants_encode_to_distinct_utc_instants():
    ny = ZoneInfo("America/New_York")
    first = Observation(ObservationId.instant(datetime(2030, 11, 3, 1, 30, fold=0, tzinfo=ny)))
    second = Observation(ObservationId.instant(datetime(2030, 11, 3, 1, 30, fold=1, tzinfo=ny)))
    a, b = encode_observation(first)["observation_instant"], encode_observation(second)["observation_instant"]
    assert b - a == timedelta(hours=1)
    assert decode_observation(encode_observation(second)) == second


def test_none_encodes_to_all_null_and_decodes_to_none():
    row = encode_observation(None)
    assert set(row.values()) == {None} and decode_observation(row) is None


def test_decoding_revalidates_through_the_contract():
    bad = {**encode_observation(Observation(ObservationId.month(2029, 12))), "observation_subperiod": 13}
    with pytest.raises(FreshnessContractError):
        decode_observation(bad)
    with pytest.raises(FreshnessContractError):
        decode_observation({**encode_observation(Observation(ObservationId.ordinal("ns", 1))), "observation_namespace": " "})
    with pytest.raises(ValueError):
        decode_observation({**encode_observation(None), "observation_kind": "week"})


@pytest.mark.parametrize("observation,extra", [
    (None, {"observation_year": 2026}),
    (None, {"observation_published_at": T}),
    (ALL_KINDS[2], {"observation_ordinal": 1}),
    (ALL_KINDS[2], {"observation_namespace": "ns"}),
    (ALL_KINDS[4], {"observation_subperiod": 1}),
    (ALL_KINDS[0], {"observation_date": date(2030, 1, 1)}),
    (ALL_KINDS[5], {"observation_year": 2029}),
])
def test_decoder_rejects_contradictory_unused_fields(observation, extra):
    with pytest.raises(ObservabilityContractError):
        decode_observation({**encode_observation(observation), **extra})


@pytest.mark.parametrize("column,value", [
    ("observation_instant", datetime(2030, 1, 3)),
    ("observation_instant", date(2030, 1, 3)),
    ("observation_published_at", datetime(2030, 1, 3)),
    ("observation_published_at", "2030-01-03"),
])
def test_decoder_never_guesses_a_timestamp_timezone(column, value):
    with pytest.raises((ObservabilityContractError, FreshnessContractError)):
        decode_observation({**encode_observation(ALL_KINDS[0]), column: value})


def test_decoder_requires_the_complete_observation_mapping():
    row = encode_observation(None)
    del row["observation_year"]
    with pytest.raises(ObservabilityContractError):
        decode_observation(row)


class DefaultingMapping:
    """A custom mapping whose __getitem__ manufactures None for any key, while keys() reports only real membership."""

    def __init__(self, data):
        self._data = dict(data)
        self.probed = []

    def keys(self):
        return self._data.keys()

    def __contains__(self, key):
        return key in self._data

    def __getitem__(self, key):
        if key not in self._data:
            self.probed.append(key)
        return self._data.get(key)


VALID_MONTH = Observation(ObservationId.month(2026, 11))


def test_required_columns_are_exactly_the_representation():
    assert obs.REQUIRED_OBSERVATION_COLUMNS == set(obs.OBSERVATION_COLUMNS) == set(encode_observation(None))
    assert set(encode_observation(VALID_MONTH)) == obs.REQUIRED_OBSERVATION_COLUMNS


@pytest.mark.parametrize("missing", ["observation_ordinal", "observation_subperiod", "observation_kind", "observation_published_at",
                                     "observation_instant", "observation_date", "observation_year", "observation_namespace"])
def test_default_producing_defaultdict_cannot_hide_a_missing_column_and_is_not_mutated(missing):
    row = defaultdict(lambda: None, encode_observation(VALID_MONTH))
    del row[missing]
    assert missing not in row
    snapshot = dict(row)
    with pytest.raises(ObservabilityContractError, match="missing required columns"):
        decode_observation(row)
    assert missing not in row and dict(row) == snapshot and len(row) == len(obs.OBSERVATION_COLUMNS) - 1


def test_missing_required_for_kind_field_fails_before_identity_construction(monkeypatch):
    row = defaultdict(lambda: None, encode_observation(VALID_MONTH))
    del row["observation_subperiod"]
    def boom(*args, **kwargs):
        raise AssertionError("ObservationId must not be constructed for an incomplete representation")
    monkeypatch.setattr(obs, "ObservationId", boom)
    with pytest.raises(ObservabilityContractError):
        decode_observation(row)


@pytest.mark.parametrize("missing", ["observation_kind", "observation_published_at"])
def test_missing_kind_or_publication_fails_even_when_the_value_would_be_none(missing):
    for observation in (None, VALID_MONTH):  # both encode published_at as None; kind is None for an absent observation
        row = encode_observation(observation)
        assert row[missing] is None or missing == "observation_kind"
        del row[missing]
        with pytest.raises(ObservabilityContractError):
            decode_observation(row)


def test_custom_defaulting_mapping_is_judged_by_its_keys_not_its_getitem():
    complete = DefaultingMapping(encode_observation(VALID_MONTH))
    assert decode_observation(complete) == VALID_MONTH and complete.probed == []
    partial = DefaultingMapping({k: v for k, v in encode_observation(VALID_MONTH).items() if k != "observation_ordinal"})
    with pytest.raises(ObservabilityContractError):
        decode_observation(partial)
    assert partial.probed == []  # the missing key was never even requested


def test_plain_dict_and_complete_defaultdict_still_decode():
    for observation in ALL_KINDS:
        assert decode_observation(encode_observation(observation)) == observation
        assert decode_observation(defaultdict(lambda: None, encode_observation(observation))) == observation
    assert decode_observation(encode_observation(None)) is None


@pytest.mark.parametrize("not_a_mapping", [None, 5, "observation_kind", [("observation_kind", None)], ("a", "b")])
def test_non_mappings_fail_closed(not_a_mapping):
    with pytest.raises(ObservabilityContractError):
        decode_observation(not_a_mapping)


def test_decoded_check_and_summary_timestamps_require_awareness():
    with pytest.raises(ObservabilityContractError):
        source_check_from_row({**encode_observation(None), "state": "no_publication", "checked_at": datetime(2030, 1, 3)})
    with pytest.raises(ObservabilityContractError):
        obs._optional_utc(datetime(2030, 1, 3))


def test_database_namespace_whitespace_set_matches_the_entire_python_set():
    sql = (Path(__file__).parents[3] / "db/init/018_market_data_observability.sql").read_text()
    encoded = re.search(r"btrim\(value,\s*U&'([^']*)'", sql).group(1)
    assert re.fullmatch(r"(?:\\[0-9A-F]{4})+", encoded)
    database_set = {chr(int(code, 16)) for code in re.findall(r"\\([0-9A-F]{4})", encoded)}
    python_set = {chr(code) for code in range(sys.maxunicode + 1) if chr(code).strip() == ""}
    assert database_set == python_set


def test_event_time_must_be_representable_after_utc_conversion():
    outside = datetime.min.replace(tzinfo=timezone(timedelta(hours=1)))
    with pytest.raises(ObservabilityContractError):
        ingestion_result_row(1, outside, IngestionOutcome.SUCCESS, None)


def test_encode_refuses_non_observations():
    with pytest.raises(ObservabilityContractError):
        encode_observation(ObservationId.year(2029))


# ----------------------------------------------------------------------------------------------------------------- source checks
def test_success_check_row_round_trips():
    check = SourceCheck(SourceCheckState.SUCCESS, T, ALL_KINDS[2])
    row = source_check_row("oil.brent.monthly", "world_bank_pink_sheet", check)
    assert row["state"] == "success" and row["error_code"] is None and row["checked_at"] == T
    assert source_check_from_row(row) == check


def test_no_publication_and_error_rows():
    row = source_check_row("fx.usdzmw", "boz", SourceCheck(SourceCheckState.NO_PUBLICATION, T))
    assert row["state"] == "no_publication" and row["observation_kind"] is None and row["error_code"] is None
    row = source_check_row("fx.usdzmw", "boz", SourceCheck(SourceCheckState.ERROR, T), "network.timeout")
    assert row["state"] == "error" and row["error_code"] == "network.timeout" and row["observation_kind"] is None
    assert source_check_from_row(row) == SourceCheck(SourceCheckState.ERROR, T)


def test_never_checked_is_never_a_row():
    with pytest.raises(ObservabilityContractError):
        source_check_row("fx.usdzmw", "boz", SourceCheck(SourceCheckState.NEVER_CHECKED))
    with pytest.raises(ObservabilityContractError):
        source_check_from_row({**encode_observation(None), "state": "never_checked", "checked_at": T})
    assert obs.PERSISTED_CHECK_STATES == set(SourceCheckState) - {SourceCheckState.NEVER_CHECKED}


@pytest.mark.parametrize("state,code", [(SourceCheckState.ERROR, None), (SourceCheckState.ERROR, "Raw exception text"),
                                        (SourceCheckState.SUCCESS, "network.timeout"), (SourceCheckState.NO_PUBLICATION, "network.timeout")])
def test_error_code_belongs_to_error_checks_only(state, code):
    check = SourceCheck(state, T, ALL_KINDS[0] if state is SourceCheckState.SUCCESS else None)
    with pytest.raises(ObservabilityContractError):
        source_check_row("fx.usdzmw", "boz", check, code)


def test_source_check_row_validates_keys_and_type():
    good = SourceCheck(SourceCheckState.NO_PUBLICATION, T)
    for dataset, source in (("FX", "boz"), ("fx.usdzmw", "Bank of Zambia"), ("", "boz")):
        with pytest.raises(ObservabilityContractError):
            source_check_row(dataset, source, good)
    with pytest.raises(ObservabilityContractError):
        source_check_row("fx.usdzmw", "boz", "success")


def test_checked_at_is_written_in_utc():
    row = source_check_row("fx.usdzmw", "boz", SourceCheck(SourceCheckState.NO_PUBLICATION, datetime(2030, 1, 3, 10, tzinfo=LUSAKA)))
    assert row["checked_at"] == T and row["checked_at"].tzinfo is UTC


# ------------------------------------------------------------------------------------------------------------------ ingestion rows
def test_ingestion_result_validation():
    assert ingestion_result_row(1, T, IngestionOutcome.SUCCESS, None)["outcome"] == "success"
    assert ingestion_result_row(1, T, IngestionOutcome.ERROR, "store.conflict")["error_code"] == "store.conflict"
    for args in ((1, T, IngestionOutcome.ERROR, None), (1, T, IngestionOutcome.SUCCESS, "store.conflict"),
                 (1, T, IngestionOutcome.ERROR, "Store failed!"), (1, T, "success", None), (0, T, IngestionOutcome.SUCCESS, None),
                 (True, T, IngestionOutcome.SUCCESS, None), ("1", T, IngestionOutcome.SUCCESS, None),
                 (1, datetime(2030, 1, 3), IngestionOutcome.SUCCESS, None), (1, "2030-01-03", IngestionOutcome.SUCCESS, None)):
        with pytest.raises(ObservabilityContractError):
            ingestion_result_row(*args)


def test_ingestion_outcomes_are_minimal():
    assert {o.value for o in IngestionOutcome} == {"success", "error"}


def test_writes_validate_before_touching_a_database():
    class NoEngine:
        def begin(self):
            raise AssertionError("the database must not be reached")
        connect = begin
    for call in (lambda: obs.record_source_check("FX", "boz", SourceCheck(SourceCheckState.NO_PUBLICATION, T), engine=NoEngine()),
                 lambda: obs.start_ingestion_attempt("fx.usdzmw", "boz", started_at=datetime(2030, 1, 3), engine=NoEngine()),
                 lambda: obs.start_ingestion_attempt("fx.usdzmw", "boz", started_at=T, source_check_id=-1, engine=NoEngine()),
                 lambda: obs.finish_ingestion_attempt(1, finished_at=T, outcome=IngestionOutcome.ERROR, engine=NoEngine()),
                 lambda: obs.fetch_latest_source_check("fx usdzmw", "boz", engine=NoEngine()),
                 lambda: obs.fetch_ingestion_timestamps("fx.usdzmw", "", engine=NoEngine())):
        with pytest.raises(ObservabilityContractError):
            call()


# ------------------------------------------------------------------------------------------------------------- no duplicate truth
def test_the_adapter_reuses_the_freshness_types_and_never_names_a_freshness_status():
    source = Path(obs.__file__).read_text()
    tree = ast.parse(source)
    classes = {n.name for n in ast.walk(tree) if isinstance(n, ast.ClassDef)}
    assert classes.isdisjoint({"SourceCheckState", "IdentityKind", "ObservationId", "Observation", "SourceCheck", "Freshness"})
    assert obs.SourceCheckState is SourceCheckState and obs.ObservationId is ObservationId
    for status in ("FRESH", "LATEST_PUBLISHED", "MARKET_CLOSED", "STALE", "UPDATE_MISSED", "UNAVAILABLE", "Freshness."):
        assert status not in source
    imports = {a.name for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
    assert not imports & {"httpx", "requests", "urllib", "aiohttp", "Freshness", "evaluate_freshness"}
    assert "now(" not in source.replace("now()", "")  # no wall clock in the persistence layer


def test_migration_and_python_grammars_agree():
    sql = (Path(__file__).parents[3] / "db/init/018_market_data_observability.sql").read_text()
    assert f"'^{obs.KEY_PATTERN.pattern}$'" in sql and f"<= {obs.KEY_MAX_LENGTH}" in sql
    assert f"'^{obs.ERROR_CODE_PATTERN.pattern}$'" in sql and f"<= {obs.ERROR_CODE_MAX_LENGTH}" in sql
    for status in ("fresh", "stale", "update_missed", "latest_published", "market_closed", "unavailable", "never_checked"):
        assert f"'{status}'" not in sql.lower()
