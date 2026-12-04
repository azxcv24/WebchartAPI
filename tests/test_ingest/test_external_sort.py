"""정렬되지 않은 원본의 바깥 정렬 (services/ingest/sorted_layout.py::external_sort).

메모리 상한을 아주 작게 잡아 파티션 여러 개로 나뉘게 한 뒤, 결과가 안정 정렬과 같은지 본다.
"""

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from webchart.config import settings
from webchart.infrastructure.raw_store import data_files
from webchart.services.ingest.sorted_layout import external_sort, is_sorted_on_disk
from webchart.services.ingest.upload import convert_to_parquet

ROWS = 30_000


@pytest.fixture(autouse=True)
def tiny_partitions(monkeypatch):
    monkeypatch.setattr(settings, "ingest_row_group_rows", 1_000)
    monkeypatch.setattr(settings, "ingest_sort_memory_bytes", 64 * 1024)  # 수십 개 파티션


def _write_source(frame: pd.DataFrame, directory, files: int = 3) -> None:
    directory.mkdir(parents=True)
    for index, part in enumerate(np.array_split(np.arange(len(frame)), files)):
        frame.iloc[part].to_parquet(directory / f"part.{index}.parquet", index=False)


def _read(directory) -> pd.DataFrame:
    tables = [pq.read_table(path) for path in data_files(directory)]
    return pa.concat_tables(tables).to_pandas()


def test_matches_stable_sort_across_many_partitions(tmp_path):
    rng = np.random.default_rng(0)
    x = rng.integers(0, 2_000, ROWS).astype(float)  # 같은 x가 많다 (파티션 경계에 걸친다)
    x[rng.choice(ROWS, 50, replace=False)] = np.nan  # 결측 x는 맨 뒤로
    frame = pd.DataFrame({"x": x, "row": np.arange(ROWS), "label": [f"r{i}" for i in range(ROWS)]})
    _write_source(frame, tmp_path / "source")

    partitions = external_sort(tmp_path / "source", tmp_path / "sorted", "x")

    assert partitions > 10
    assert not (tmp_path / "sorted.spill").exists()
    actual = _read(tmp_path / "sorted")
    expected = frame.sort_values("x", kind="stable", na_position="last").reset_index(drop=True)
    pd.testing.assert_frame_equal(actual, expected)
    assert is_sorted_on_disk(tmp_path / "sorted", "x")
    assert max(pq.ParquetFile(p).metadata.num_rows for p in data_files(tmp_path / "sorted")) < ROWS


def test_time_column_sorts_on_exact_timestamps(tmp_path):
    """정렬은 정규 좌표(float)가 아니라 원래 타임스탬프 값으로 한다 (나노초 단위까지)."""
    base = pd.Timestamp("2026-01-01", tz="UTC").value
    nanos = base + np.arange(ROWS, dtype=np.int64) * 3  # float64로는 구분되지 않는 간격
    rng = np.random.default_rng(1)
    order = rng.permutation(ROWS)
    frame = pd.DataFrame({"ts": pd.to_datetime(nanos[order], utc=True), "v": order.astype(float)})
    _write_source(frame, tmp_path / "source")

    external_sort(tmp_path / "source", tmp_path / "sorted", "ts")

    actual = _read(tmp_path / "sorted")
    assert actual["ts"].is_monotonic_increasing
    np.testing.assert_array_equal(actual["v"].to_numpy(), np.arange(ROWS, dtype=float))


def test_single_partition_when_it_fits(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "ingest_sort_memory_bytes", 1024**3)
    frame = pd.DataFrame({"x": np.random.default_rng(2).permutation(ROWS).astype(float)})
    _write_source(frame, tmp_path / "source")
    assert external_sort(tmp_path / "source", tmp_path / "sorted", "x") == 1
    assert is_sorted_on_disk(tmp_path / "sorted", "x")


def test_unsorted_upload_goes_through_external_sort():
    rng = np.random.default_rng(3)
    frame = pd.DataFrame({"x": rng.permutation(ROWS).astype(float), "y": rng.normal(size=ROWS)})
    source = settings.data_dir / "uploads" / "unsorted.parquet"
    frame.to_parquet(source, index=False)

    meta = convert_to_parquet(source, "unsorted")

    data_dir = settings.data_dir / "datasets" / "unsorted" / "data"
    assert meta.sort_column == "x" and meta.row_count == ROWS
    assert meta.partition_count > 1
    assert is_sorted_on_disk(data_dir, "x")
    stored = _read(data_dir)
    expected = frame.sort_values("x", kind="stable").reset_index(drop=True)
    pd.testing.assert_frame_equal(stored, expected)
