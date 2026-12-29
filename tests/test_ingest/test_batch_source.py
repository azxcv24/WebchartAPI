"""배치 스트리밍 인제스트 (services/ingest/batch_source.py, sorted_layout.RunWriter).

Dask를 걷어 내고 배치 하나씩 읽어 쓰게 바꾼 뒤에도 이전과 같은 표가 되는지 본다.
첫 블록 타입 추론이 뒤쪽 블록에서 깨지지 않는지는 블록 크기를 아주 작게 잡아 확인한다.
"""

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from webchart.config import settings
from webchart.infrastructure.raw_store import data_files
from webchart.services.ingest import batch_source
from webchart.services.ingest.batch_source import open_batches
from webchart.services.ingest.sorted_layout import RunWriter, SortCheck
from webchart.services.ingest.time_columns import SAMPLE_ROWS
from webchart.services.ingest.upload import convert_to_parquet


def _stored(dataset_id: str) -> pd.DataFrame:
    data_dir = settings.data_dir / "datasets" / dataset_id / "data"
    return pa.concat_tables(pq.read_table(path) for path in data_files(data_dir)).to_pandas()


@pytest.fixture
def tiny_blocks(monkeypatch):
    """CSV·JSON 블록을 아주 작게 잡아 타입 추론이 앞부분 몇 줄로만 되게 한다."""
    monkeypatch.setattr(batch_source, "READ_BLOCK_BYTES", 256)


def test_csv_integers_become_floats_even_if_later_blocks_have_decimals(tmp_data_dir, tiny_blocks):
    rows = 2_000
    frame = pd.DataFrame({"x": np.arange(rows), "y": np.arange(rows)})
    lines = ["x,y"] + [f"{x},{y}" for x, y in zip(frame.x, frame.y, strict=True)]
    lines[-1] = f"{rows - 1},0.5"  # 뒤쪽 블록에만 소수가 있다
    lines[-2] = f"{rows - 2},"  # 결측도
    source = tmp_data_dir / "uploads" / "late-decimal.csv"
    source.write_text("\n".join(lines) + "\n")

    meta = convert_to_parquet(source, "late-decimal")

    stored = _stored("late-decimal")
    assert meta.row_count == rows
    assert stored["x"].dtype == np.float64
    assert stored["y"].iloc[-1] == 0.5
    assert np.isnan(stored["y"].iloc[-2])


def test_csv_header_names_follow_pandas(tmp_data_dir):
    source = tmp_data_dir / "uploads" / "names.csv"
    source.write_text(",a,a,b\n0,1,2,3\n1,4,5,6\n")

    convert_to_parquet(source, "names")

    assert list(_stored("names").columns) == ["Unnamed: 0", "a", "a.1", "b"]


def test_time_strings_parse_like_pandas_with_fallback_for_bad_values(tmp_data_dir, tiny_blocks):
    """빠른 길(Arrow 파서)이 받지 않는 형식·잘못된 값이 섞인 배치는 pandas로 파싱한다."""
    rows = SAMPLE_ROWS + 500  # 특이한 값은 감지 표본 뒤에 둔다
    stamps = pd.date_range("2026-01-01", periods=rows, freq="min")
    text = [str(stamp) for stamp in stamps]
    text[SAMPLE_ROWS + 100] = "20260101"  # ISO 8601이지만 Arrow가 받지 않는 형식
    text[SAMPLE_ROWS + 200] = "not a time"  # 결측이 된다
    source = tmp_data_dir / "uploads" / "times.csv"
    pd.DataFrame({"ts": text, "v": range(rows)}).to_csv(source, index=False)

    convert_to_parquet(source, "times")

    stored = _stored("times").set_index("v")["ts"]
    assert stored.dtype == "datetime64[ns]"
    assert stored[0] == stamps[0]
    assert stored[SAMPLE_ROWS + 100] == pd.Timestamp("2026-01-01")
    assert pd.isna(stored[SAMPLE_ROWS + 200])
    assert stored[rows - 1] == stamps[rows - 1]


def test_naive_time_column_converts_late_offsets_to_utc_wall_clock(tmp_data_dir, tiny_blocks):
    rows = SAMPLE_ROWS + 100
    text = [str(stamp) for stamp in pd.date_range("2026-01-01", periods=rows, freq="s")]
    text[-1] = "2026-01-02T09:00:00+09:00"  # 감지 표본(앞부분)에는 오프셋이 없었다
    source = tmp_data_dir / "uploads" / "late-offset.csv"
    pd.DataFrame({"ts": text, "v": range(rows)}).to_csv(source, index=False)

    convert_to_parquet(source, "late-offset")

    stored = _stored("late-offset")["ts"]
    assert stored.dtype == "datetime64[ns]"
    assert stored.iloc[0] == pd.Timestamp("2026-01-01 00:00:00")
    assert stored.iloc[-1] == pd.Timestamp("2026-01-02 00:00:00")


def test_json_lines(tmp_data_dir, tiny_blocks):
    frame = pd.DataFrame(
        {
            "ts": [str(t) for t in pd.date_range("2026-01-01", periods=100, freq="s")],
            "v": np.arange(100),
            "label": [f"r{i}" for i in range(100)],
        }
    )
    source = tmp_data_dir / "uploads" / "lines.json"
    frame.to_json(source, orient="records", lines=True)

    meta = convert_to_parquet(source, "lines")

    stored = _stored("lines")
    assert meta.row_count == 100
    assert meta.sort_column == "ts"
    assert stored["ts"].iloc[-1] == pd.Timestamp("2026-01-01 00:01:39")
    assert stored["v"].tolist() == list(range(100))
    assert stored["label"].iloc[-1] == "r99"


def test_parquet_drops_pandas_index_column(tmp_data_dir):
    frame = pd.DataFrame({"x": [1.0, 2.0, 3.0]}, index=pd.Index([10, 20, 30], name="row_id"))
    source = tmp_data_dir / "uploads" / "indexed.parquet"
    frame.to_parquet(source)  # 이름 있는 인덱스는 컬럼으로 저장된다
    assert "row_id" in pq.read_schema(source).names

    convert_to_parquet(source, "indexed")

    assert list(_stored("indexed").columns) == ["x"]


def test_run_writer_makes_uniform_row_groups_and_rolls_files(tmp_path):
    schema = pa.schema([("x", pa.float64())])
    sizes = [7, 300, 1, 55, 1_000, 3]  # 로우그룹(100행)과 맞지 않는 배치들
    start = 0
    with RunWriter(tmp_path / "out", schema, "x", row_group_rows=100, file_bytes=2_000) as writer:
        for size in sizes:
            writer.write(pa.record_batch([pa.array(np.arange(start, start + size, dtype=float))],
                                         schema=schema))  # fmt: skip
            start += size

    files = data_files(tmp_path / "out")
    groups = [
        pq.ParquetFile(path).metadata.row_group(i).num_rows
        for path in files
        for i in range(pq.ParquetFile(path).metadata.num_row_groups)
    ]
    assert len(files) > 1
    assert groups[:-1] == [100] * (len(groups) - 1)
    assert sum(groups) == sum(sizes)
    assert writer.is_sorted
    x = pa.concat_tables(pq.read_table(path) for path in files).column("x").to_numpy()
    assert np.array_equal(x, np.arange(sum(sizes), dtype=float))


def test_run_writer_leaves_schema_file_for_empty_source(tmp_path):
    schema = pa.schema([("x", pa.float64()), ("label", pa.string())])
    with RunWriter(tmp_path / "out", schema, "x"):
        pass

    (path,) = data_files(tmp_path / "out")
    assert pq.read_schema(path).names == ["x", "label"]
    assert pq.ParquetFile(path).metadata.num_rows == 0


def test_sort_check_compares_timestamps_exactly():
    """float64 정규 좌표로는 같은 값이 되는 3ns 차이도 순서로 본다."""
    base = pd.Timestamp("2026-01-01", tz="UTC").value
    ascending = pa.array(base + np.arange(10, dtype=np.int64) * 3, pa.timestamp("ns", tz="UTC"))
    swapped = pa.array(base + np.array([0, 3, 9, 6], dtype=np.int64), pa.timestamp("ns"))

    check = SortCheck()
    check.observe(ascending)
    assert check.is_sorted

    check = SortCheck()
    check.observe(swapped)
    assert not check.is_sorted


def test_sort_check_requires_missing_values_last():
    check = SortCheck()
    check.observe(pa.array([1.0, 2.0, None]))
    check.observe(pa.array([None, float("nan")]))
    assert check.is_sorted
    check.observe(pa.array([3.0]))
    assert not check.is_sorted


def test_open_batches_rejects_unknown_format(tmp_path):
    from webchart.core.errors import UnsupportedFormatError

    with pytest.raises(UnsupportedFormatError):
        open_batches(tmp_path / "data.bin")


def test_parquet_sources_are_read_without_pre_buffering(tmp_path, monkeypatch):
    """pyarrow 26+의 기본 pre_buffer=True는 iter_batches가 파일 전체를 메모리에 쌓는다."""
    path = tmp_path / "source.parquet"
    pq.write_table(pa.table({"x": [1.0, 2.0]}), path)
    opened: list[dict] = []
    original = pq.ParquetFile

    def recording(*args, **kwargs):
        opened.append(kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(batch_source.pq, "ParquetFile", recording)
    source = open_batches(path)
    assert sum(batch.num_rows for batch in source.batches) == 2
    assert opened and all(kwargs.get("pre_buffer") is False for kwargs in opened)
