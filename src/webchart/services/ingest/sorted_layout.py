"""인제스트 저장 규칙: x 정렬 + 작은 로우그룹 (계획 문서 2.7, D6 해소).

원본을 정렬 컬럼 오름차순으로, 일정한 행 수의 로우그룹으로 나눠 저장한다. 그러면
로우그룹마다 x 범위가 겹치지 않아, 범위 질의가 필요한 로우그룹만 읽을 수 있다
(infrastructure/raw_store.py).

정렬 비용: 시계열은 대부분 이미 정렬되어 들어오므로, 먼저 그대로 쓴 뒤 정렬 컬럼 하나만
읽어 정렬 여부를 검사하고, 정렬되지 않았을 때만 정렬해 다시 쓴다.

정렬은 범위 분할 바깥 정렬이다 (external_sort). 메모리는 파티션 하나 크기
(settings.ingest_sort_memory_bytes)에 묶여 원본 크기와 무관하다. 이전의 Dask sort_values는
행당 약 185바이트를 메모리에 올려 10억 행이면 약 185GB가 필요했다.
"""

import logging
import math
import shutil
from pathlib import Path

import dask.dataframe as dd
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from webchart.config import settings
from webchart.core.errors import DatasetProcessingError
from webchart.infrastructure.raw_store import data_files
from webchart.services.data.x_domain import canonical_from_arrow

logger = logging.getLogger("webchart.ingest.sorted_layout")


def choose_sort_column(sample: pd.DataFrame, requested: str | None = None) -> str | None:
    """원본을 정렬할 컬럼을 고른다.

    우선순위: 요청한 컬럼 → 표본에서 이미 오름차순인 수치·시간 컬럼(인덱스 역할일 가능성이
    높다) → 첫 시간 컬럼 → 첫 수치 컬럼. 후보가 없으면 None (정렬하지 않는다).
    """
    if requested is not None:
        if requested not in sample.columns:
            raise DatasetProcessingError(f"정렬 컬럼 '{requested}'이 데이터에 없다")
        if not _is_axis_candidate(sample[requested]):
            raise DatasetProcessingError(f"정렬 컬럼 '{requested}'은 수치나 시간이어야 한다")
        return requested

    candidates = [str(name) for name in sample.columns if _is_axis_candidate(sample[name])]
    for name in candidates:
        values = sample[name].dropna()
        if len(values) > 1 and values.is_monotonic_increasing:
            return name
    for name in candidates:
        if pd.api.types.is_datetime64_any_dtype(sample[name]):
            return name
    return candidates[0] if candidates else None


def write_sorted(ddf: dd.DataFrame, data_dir: Path, sort_column: str | None) -> None:
    """ddf를 data_dir에 정렬된 Parquet으로 쓴다. 이미 있으면 교체한다."""
    staging = data_dir.with_name(f"{data_dir.name}.staging")
    for leftover in (staging, data_dir):
        if leftover.exists():
            shutil.rmtree(leftover)

    _write(ddf, staging)
    if sort_column is None or is_sorted_on_disk(staging, sort_column):
        staging.rename(data_dir)
        return

    logger.info(f"원본이 '{sort_column}' 기준으로 정렬되어 있지 않아 정렬한다: {data_dir}")
    partitions = external_sort(staging, data_dir, sort_column)
    logger.info(f"정렬 완료: 파티션 {partitions}개 → {data_dir}")
    shutil.rmtree(staging)


# 바깥 정렬에서 원본을 읽는 배치 크기 (행)
SORT_BATCH_ROWS = 1 << 20
# 파티션 경계값을 정할 표본 크기 (행)
SORT_SAMPLE_ROWS = 1 << 20


def external_sort(
    source_dir: Path, target_dir: Path, column: str, memory_bytes: int | None = None
) -> int:
    """source_dir의 Parquet을 column 오름차순(결측은 맨 뒤)으로 target_dir에 다시 쓴다.

    1. 정렬 컬럼만 읽은 표본으로 파티션 경계값을 정한다 (파티션 하나 ≈ memory_bytes,
       압축 해제 기준).
    2. 원본을 배치씩 읽어 행마다 경계값으로 파티션을 정하고, 파티션별 임시 Arrow 파일
       (lz4)에 덧붙인다.
    3. 파티션을 차례로 읽어 메모리에서 정렬하고 로우그룹 단위 Parquet 파일 하나로 쓴다.

    같은 값의 행은 원래 순서를 지킨다 (안정 정렬). 최대 메모리는 파티션 하나의 약 3배다.
    같은 값이 아주 많아 한 파티션에 몰리면 그 파티션은 memory_bytes보다 커질 수 있다.

    Returns:
        쓴 파티션(파일) 수
    """
    budget = settings.ingest_sort_memory_bytes if memory_bytes is None else memory_bytes
    files = data_files(source_dir)
    total_rows, total_bytes = _parquet_size(files)
    bounds = _partition_bounds(files, column, math.ceil(total_bytes / max(budget, 1)), total_rows)
    missing_part = len(bounds) + 1  # 결측 x는 마지막 파티션

    spill_dir = target_dir.with_name(f"{target_dir.name}.spill")
    shutil.rmtree(spill_dir, ignore_errors=True)
    spill_dir.mkdir(parents=True)
    target_dir.mkdir(parents=True)
    try:
        spilled = _spill_partitions(files, column, bounds, missing_part, spill_dir)
        metadata = pq.ParquetFile(files[0]).schema_arrow.metadata
        for index, part in enumerate(spilled):
            path = spill_dir / f"{part}.arrow"
            with pa.memory_map(str(path)) as source:
                table = pa.ipc.open_file(source).read_all()
            if part != missing_part:
                order = pc.sort_indices(table, sort_keys=[(column, "ascending")])
                table = table.take(order)
            pq.write_table(
                table.replace_schema_metadata(metadata),
                target_dir / f"part.{index}.parquet",
                row_group_size=settings.ingest_row_group_rows,
            )
            del table
            path.unlink()
        return len(spilled)
    finally:
        shutil.rmtree(spill_dir, ignore_errors=True)


def _parquet_size(files: list[Path]) -> tuple[int, int]:
    """(전체 행 수, 압축 해제 크기 바이트). Parquet footer만 읽는다."""
    rows = size = 0
    for path in files:
        metadata = pq.ParquetFile(path).metadata
        rows += metadata.num_rows
        size += sum(metadata.row_group(i).total_byte_size for i in range(metadata.num_row_groups))
    return rows, size


def _partition_bounds(
    files: list[Path], column: str, partitions: int, total_rows: int
) -> np.ndarray:
    """파티션 경계값 (오름차순, 중복 없음). 값 v는 searchsorted(bounds, v, "right")번 파티션."""
    if partitions <= 1:
        return np.empty(0)
    stride = max(1, total_rows // SORT_SAMPLE_ROWS)
    samples = []
    for path in files:
        x = canonical_from_arrow(pq.read_table(path, columns=[column]).column(column))
        samples.append(x[::stride])
    sample = np.concatenate(samples)
    sample = sample[~np.isnan(sample)]
    if len(sample) == 0:
        return np.empty(0)
    return np.unique(np.quantile(sample, np.arange(1, partitions) / partitions))


def _spill_partitions(
    files: list[Path], column: str, bounds: np.ndarray, missing_part: int, spill_dir: Path
) -> list[int]:
    """원본 행을 파티션별 임시 Arrow 파일에 나눠 쓴다. 행이 있는 파티션 번호(오름차순)."""
    options = pa.ipc.IpcWriteOptions(compression="lz4")
    writers: dict[int, pa.ipc.RecordBatchFileWriter] = {}
    try:
        for path in files:
            for batch in pq.ParquetFile(path).iter_batches(batch_size=SORT_BATCH_ROWS):
                x = canonical_from_arrow(batch.column(column))
                part = np.where(np.isnan(x), missing_part, np.searchsorted(bounds, x, "right"))
                order = np.argsort(part, kind="stable")
                counts = np.bincount(part, minlength=missing_part + 1)
                offsets = np.concatenate([[0], np.cumsum(counts)])
                grouped = batch.take(pa.array(order))
                for index in np.flatnonzero(counts):
                    writer = writers.get(int(index))
                    if writer is None:
                        writer = pa.ipc.new_file(
                            str(spill_dir / f"{index}.arrow"), batch.schema, options=options
                        )
                        writers[int(index)] = writer
                    writer.write_batch(grouped.slice(int(offsets[index]), int(counts[index])))
    finally:
        for writer in writers.values():
            writer.close()
    return sorted(writers)


def is_sorted_on_disk(data_dir: Path, column: str) -> bool:
    """저장 순서대로 읽었을 때 column이 오름차순인지. 결측은 맨 뒤에만 있어야 한다.

    컬럼 하나만 파일 단위로 읽으므로 메모리 사용은 파일 하나의 컬럼 크기다.
    """
    previous_last = -np.inf
    seen_missing = False
    for path in data_files(data_dir):
        x = canonical_from_arrow(pq.read_table(path, columns=[column]).column(column))
        is_valid = ~np.isnan(x)
        if seen_missing and is_valid.any():
            return False
        if not is_valid.all():
            first_missing = int(np.argmin(is_valid))
            if is_valid[first_missing:].any():
                return False
            seen_missing = True
            x = x[:first_missing]
        if len(x) == 0:
            continue
        if x[0] < previous_last or np.any(np.diff(x) < 0):
            return False
        previous_last = float(x[-1])
    return True


def _write(ddf: dd.DataFrame, target: Path) -> None:
    ddf.to_parquet(
        target,
        engine="pyarrow",
        write_index=False,
        row_group_size=settings.ingest_row_group_rows,
    )


def _is_axis_candidate(values: pd.Series) -> bool:
    if pd.api.types.is_bool_dtype(values):
        return False
    return bool(
        pd.api.types.is_numeric_dtype(values) or pd.api.types.is_datetime64_any_dtype(values)
    )
