"""시간 컬럼 감지·변환과 시간축 메타데이터 테스트 (D3 회귀 방지)."""

import pandas as pd
import pytest

from webchart.models.dataset import ColumnKind
from webchart.services.ingest.time_columns import TimeColumn, detect_time_columns
from webchart.services.ingest.upload import convert_to_parquet


class TestDetect:
    def test_detects_naive_and_offset_columns(self):
        sample = pd.DataFrame(
            {
                "naive": ["2026-01-01 00:00:00", "2026-01-01 00:00:01"],
                "offset": ["2026-01-01T00:00:00+09:00", "2026-01-01T00:00:00+00:00"],
                "value": [1.0, 2.0],
            }
        )
        assert detect_time_columns(sample) == [
            TimeColumn("naive", is_tz_aware=False),
            TimeColumn("offset", is_tz_aware=True),
        ]

    @pytest.mark.parametrize(
        "values",
        [
            ["cat_1", "cat_2"],
            ["2026-01-01", "not a date"],  # 하나라도 실패하면 범주형으로 본다
            [None, None],
        ],
    )
    def test_ignores_non_time_strings(self, values):
        assert detect_time_columns(pd.DataFrame({"c": values})) == []


def _ingest_csv(tmp_data_dir, frame: pd.DataFrame, dataset_id: str):
    source = tmp_data_dir / "uploads" / f"{dataset_id}.csv"
    frame.to_csv(source, index=False)
    return convert_to_parquet(source, dataset_id)


def test_csv_time_column_gets_canonical_bounds(tmp_data_dir):
    frame = pd.DataFrame(
        {
            "ts": pd.date_range("2026-01-01", periods=100, freq="s").astype(str),
            "v": range(100),
        }
    )
    meta = _ingest_csv(tmp_data_dir, frame, "csv-time")
    ts = next(c for c in meta.columns if c.name == "ts")

    assert ts.kind is ColumnKind.TIME
    assert ts.timezone is None
    assert ts.min_value == "2026-01-01T00:00:00"
    assert ts.min_numeric == pd.Timestamp("2026-01-01").value
    assert ts.max_numeric == pd.Timestamp("2026-01-01 00:01:39").value


def test_csv_offsets_are_stored_as_utc(tmp_data_dir):
    frame = pd.DataFrame({"ts": ["2026-01-01T09:00:00+09:00", "2026-01-01T01:00:00+00:00"]})
    meta = _ingest_csv(tmp_data_dir, frame, "csv-offset")
    ts = next(c for c in meta.columns if c.name == "ts")

    assert ts.kind is ColumnKind.TIME
    assert ts.timezone == "UTC"
    assert ts.min_numeric == pd.Timestamp("2026-01-01T00:00:00Z").value


def test_category_strings_stay_strings(tmp_data_dir, sample_csv):
    meta = convert_to_parquet(sample_csv, "categories")
    category = next(c for c in meta.columns if c.name == "category")
    assert category.kind is ColumnKind.OTHER
    assert category.min_numeric is None


# ── 느슨한 감지: ISO 8601 밖의 형식, 숫자 epoch, 정수 날짜 ──────────────────────


def _loose(values, name="c", **kwargs):
    import pyarrow as pa

    from webchart.services.ingest.time_columns import detect_time_column

    return detect_time_column(name, pa.array(values), is_loose=True, **kwargs)


def _converted(values, column):
    import pyarrow as pa

    from webchart.services.ingest.ingest_options import DEFAULT_NA_VALUES
    from webchart.services.ingest.time_columns import to_timestamp

    array, failed, _ = to_timestamp(pa.array(values), column, list(DEFAULT_NA_VALUES))
    return array.to_pandas().tolist(), failed


class TestLooseFormats:
    @pytest.mark.parametrize(
        ("values", "expected", "label"),
        [
            (["2024.1.2 13:00:05", "2024.12.31 23:59:59"], "2024-01-02 13:00:05", None),
            (["2024. 1. 2.", "2024. 1. 3."], "2024-01-02", "YYYY.MM.DD"),
            (["2024-01-02 오후 3:04:05", "2024-01-02 오전 11:00:00"], "2024-01-02 15:04:05", None),
            (["2024/01/02 3:04 PM", "2024/01/02 12:10 AM"], "2024-01-02 15:04", None),
            (["2024년 1월 2일", "2024년 12월 31일"], "2024-01-02", "YYYY년 M월 D일"),
            (["2024년 1월 2일 13시 4분 5초"], "2024-01-02 13:04:05", None),
            (["20240102130000", "20240102130001"], "2024-01-02 13:00:00", None),
            (["20240102 130000.250"], "2024-01-02 13:00:00.250", None),
            (["2024-01-02 13:00:05,123456"], "2024-01-02 13:00:05.123456", None),
        ],
    )
    def test_formats(self, values, expected, label):
        column = _loose(values)
        assert column is not None
        converted, failed = _converted(values, column)
        assert converted[0] == pd.Timestamp(expected)
        assert failed == 0
        if label is not None:
            assert column.label == label

    def test_strict_detection_keeps_previous_behaviour(self):
        """Parquet처럼 타입이 있는 원본(is_loose=False)은 ISO 8601만 본다."""
        sample = pd.DataFrame({"k": ["2024년 1월 2일"], "n": [1704164645000]})
        assert detect_time_columns(sample) == []

    @pytest.mark.parametrize(
        ("values", "order", "is_ambiguous", "first"),
        [
            (["13/02/2024", "01/03/2024"], "dmy", False, "2024-02-13"),
            (["02/13/2024", "03/01/2024"], "mdy", False, "2024-02-13"),
            (["01/02/2024", "03/04/2024"], "mdy", True, "2024-01-02"),  # '/'는 미국식
            (["01.02.2024", "03.04.2024"], "dmy", True, "2024-02-01"),  # '.'는 유럽식
        ],
    )
    def test_day_month_order(self, values, order, is_ambiguous, first):
        column = _loose(values)
        assert column.pattern == order
        assert column.is_ambiguous_order is is_ambiguous
        assert ("모호" in column.describe()) is is_ambiguous
        assert _converted(values, column)[0][0] == pd.Timestamp(first)

    def test_impossible_dates_are_not_time(self):
        assert _loose(["13/13/2024", "01/02/2024"]) is None
        assert _loose(["2024-02-30", "2024-02-01"]) is None

    def test_mixed_strings_are_not_time(self):
        assert _loose(["2024년 1월 2일", "내일"]) is None

    def test_values_outside_sample_become_missing_and_are_counted(self):
        column = _loose(["2024. 1. 2.", "2024. 1. 3."])
        converted, failed = _converted(["2024. 1. 4.", "언젠가", "-", None], column)
        assert converted[0] == pd.Timestamp("2024-01-04")
        assert pd.isna(converted[1]) and pd.isna(converted[2])
        assert failed == 1  # 결측 표기 '-'와 None은 세지 않는다


class TestNumericTime:
    @pytest.mark.parametrize(
        ("values", "unit"),
        [
            ([1_704_164_645.0, 1_704_164_646.5], "s"),
            ([1_704_164_645_000.0, 1_704_164_646_000.0], "ms"),
            ([1_704_164_645_000_000.0], "us"),
            ([1_704_164_645_000_000_000], "ns"),
        ],
    )
    def test_epoch_units_need_time_like_name(self, values, unit):
        column = _loose(values, name="timestamp")
        assert column.epoch_unit == unit
        assert column.is_tz_aware
        converted, _ = _converted(values, column)
        assert converted[0] == pd.Timestamp("2024-01-02 03:04:05", tz="UTC")
        assert _loose(values, name="value") is None

    def test_epoch_outside_plausible_range_is_not_time(self):
        assert _loose([12.0, 3600.0], name="elapsed_time") is None

    @pytest.mark.parametrize(
        "name", ["ts", "event_time", "created_at", "측정일시", "날짜", "unix_ts", "dt"]
    )
    def test_time_like_names(self, name):
        from webchart.services.ingest.time_columns import is_time_like_name

        assert is_time_like_name(name)

    @pytest.mark.parametrize("name", ["runtime", "uptime", "status", "value", "delta"])
    def test_not_time_like_names(self, name):
        from webchart.services.ingest.time_columns import is_time_like_name

        assert not is_time_like_name(name)

    def test_compact_integer_dates(self):
        column = _loose([20240102.0, 20240103.0], name="date")
        assert column.is_compact_number
        assert _converted([20240102.0, 202401021305.0, 20240102130501.0], column)[0] == [
            pd.Timestamp("2024-01-02"),
            pd.Timestamp("2024-01-02 13:05"),
            pd.Timestamp("2024-01-02 13:05:01"),
        ]

    def test_compact_integers_without_name_hint_need_many_values(self):
        few = [20240102.0, 20240103.0]
        many = [20240101.0 + day for day in range(12)]
        assert _loose(few, name="v") is None
        assert _loose(many, name="v").is_compact_number


def test_explicit_time_format_wins():
    column = _loose(["02-01-2024 13h", "03-01-2024 14h"], time_format="%d-%m-%Y %Hh")
    assert column.strptime_format == "%d-%m-%Y %Hh"
    assert _converted(["02-01-2024 13h"], column)[0][0] == pd.Timestamp("2024-01-02 13:00")


def test_time_of_day_detection():
    import pyarrow as pa

    from webchart.services.ingest.time_columns import detect_time_of_day, time_of_day_nanos

    assert detect_time_of_day(pa.array(["13:04:05", "오후 1:00"]), []) == "clock"
    assert detect_time_of_day(pa.array(["13시 4분", "9시"]), []) == "korean_clock"
    assert detect_time_of_day(pa.array(["25:00:00"]), []) is None
    nanos, is_valid = time_of_day_nanos(pa.array(["00:00:01.5", "bad"]), "clock")
    assert nanos[0] == 1_500_000_000 and is_valid.tolist() == [True, False]


def test_epoch_time_format_without_time_column_only_takes_plausible_columns():
    assert _loose([2.5, 3.5], name="y", time_format="epoch_s") is None
    assert _loose([1_704_164_645.0], name="v", time_format="epoch_s").epoch_unit == "s"
