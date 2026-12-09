"""인제스트 저장 규칙: x 정렬 + 작은 로우그룹 (계획 문서 2.7, D6 해소).

원본을 정렬 컬럼 오름차순으로, 일정한 행 수의 로우그룹으로 나눠 저장한다. 그러면
로우그룹마다 x 범위가 겹치지 않아, 범위 질의가 필요한 로우그룹만 읽을 수 있다
(infrastructure/raw_store.py).

정렬 비용: 시계열은 대부분 이미 정렬되어 들어오므로, 먼저 받은 순서대로 쓰면서 정렬 여부를
지켜보고(RunWriter), 정렬되지 않았을 때만 정렬해 다시 쓴다.

정렬은 범위 분할 바깥 정렬이다 (external_sort). 메모리는 파티션 하나 크기
(settings.ingest_sort_memory_bytes)에 묶여 원본 크기와 무관하다. 이전의 Dask sort_values는
행당 약 185바이트를 메모리에 올려 10억 행이면 약 185GB가 필요했다.
"""

import logging
import math
import shutil
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from types import TracebackType

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from webchart.config import settings
from webchart.core.errors import DatasetProcessingError
from webchart.infrastructure.raw_store import data_files
from webchart.services.data.x_domain import canonical_from_arrow
from webchart.services.ingest.batch_source import BatchSource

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


def write_sorted(source: BatchSource, data_dir: Path, sort_column: str | None) -> None:
    """배치를 data_dir에 정렬된 Parquet으로 쓴다. 이미 있으면 교체한다.

    받은 순서대로 스테이징에 쓰면서 정렬 컬럼을 지켜본다. 이미 정렬되어 있으면 스테이징이 그대로
    결과가 되고(원본을 한 번만 쓴다), 아니면 바깥 정렬로 다시 쓴다. 실패하면 쓰다 만 디렉터리를
    지운다.
    """
    staging = data_dir.with_name(f"{data_dir.name}.staging")
    for leftover in (staging, data_dir):
        if leftover.exists():
            shutil.rmtree(leftover)

    try:
        with RunWriter(staging, source.schema, sort_column) as writer:
            for batch in source.batches:
                writer.write(batch)
        if sort_column is None or writer.is_sorted:
            staging.rename(data_dir)
            return
        logger.info(f"원본이 '{sort_column}' 기준으로 정렬되어 있지 않아 정렬한다: {data_dir}")
        partitions = external_sort(staging, data_dir, sort_column)
        logger.info(f"정렬 완료: 파티션 {partitions}개 → {data_dir}")
    except BaseException:
        shutil.rmtree(data_dir, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)


# 결과 파일 하나의 목표 크기 (Arrow 메모리 기준 바이트). 넘으면 로우그룹 경계에서 다음 파일로.
# 파일 하나가 쓰기 스레드 하나의 일감이다. 인제스트 메모리 ≈ (쓰기 스레드 수 + 1) × 이 크기.
RUN_FILE_BYTES = 128 << 20


def parquet_write_options(schema: pa.Schema) -> dict[str, object]:
    """원본 Parquet 쓰기 옵션. 사전 인코딩은 문자열·바이너리 컬럼에만 쓴다.

    pyarrow 기본값은 모든 컬럼에 사전 인코딩을 시도한다. 값이 거의 다른 실수·시간 컬럼은
    사전이 페이지 상한을 넘어 일반 인코딩으로 되돌아가는데, 그 시도가 쓰기 시간의 대부분이었고
    파일도 더 컸다 (3천만 행, 실수 3컬럼: 8.5s·781MB → 1.5s·597MB, 다시 읽기도 30% 빠르다).
    """
    dictionary_columns = [
        field.name
        for field in schema
        if pa.types.is_string(field.type)
        or pa.types.is_large_string(field.type)
        or pa.types.is_binary(field.type)
        or pa.types.is_large_binary(field.type)
        or pa.types.is_dictionary(field.type)
    ]
    return {"use_dictionary": dictionary_columns, "compression": "snappy"}


class RunWriter:
    """배치를 받은 순서대로 로우그룹 단위 Parquet 파일들(part.{n}.parquet)에 쓴다.

    - 배치 크기와 상관없이 로우그룹이 settings.ingest_row_group_rows 행이 되게, 남는 행을 다음
      배치와 합쳐 쓴다 (마지막 로우그룹만 짧다). zone map이 로우그룹 단위라 크기가 고르게 한다.
    - 로우그룹을 file_bytes만큼 모으면 그 파일을 쓰기 스레드에 넘기고 다음 파일을 모은다.
      Parquet 쓰기(인코딩·압축)는 GIL을 놓아 파일 여러 개를 동시에 쓴다. 파일 번호는 받은
      순서라 파일을 이어 읽으면 원래 순서다 (정렬된 원본은 파일 사이에서도 정렬되어 있다).
    - 동시에 쓰는 파일은 write_threads개까지다. 그보다 많이 모이면 하나가 끝날 때까지 기다리므로
      메모리는 (write_threads + 1) × file_bytes 정도로 원본 크기와 무관하다.
    - sort_column을 주면 쓰는 순서대로 오름차순인지 지켜본다 (is_sorted, SortCheck).
    """

    def __init__(
        self,
        target_dir: Path,
        schema: pa.Schema,
        sort_column: str | None = None,
        row_group_rows: int | None = None,
        file_bytes: int | None = None,
        write_threads: int | None = None,
    ) -> None:
        self.target_dir = target_dir
        self.schema = schema
        self.sort_column = sort_column
        self.row_group_rows = row_group_rows or settings.ingest_row_group_rows
        self.file_bytes = RUN_FILE_BYTES if file_bytes is None else file_bytes
        self.write_threads = max(1, write_threads or settings.ingest_write_threads)
        self._sort_check = SortCheck()
        self._pending: list[pa.RecordBatch] = []
        self._pending_rows = 0
        self._groups: list[pa.Table] = []  # 다음 파일에 들어갈 로우그룹
        self._group_bytes = 0
        self._file_count = 0
        self._pool: ThreadPoolExecutor | None = None
        self._writing = threading.BoundedSemaphore(self.write_threads)
        self._files: list[Future[None]] = []

    @property
    def is_sorted(self) -> bool:
        return self._sort_check.is_sorted

    def __enter__(self) -> "RunWriter":
        self.target_dir.mkdir(parents=True)
        self._pool = ThreadPoolExecutor(self.write_threads, thread_name_prefix="ingest-write")
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        assert self._pool is not None
        try:
            if exc_type is None:
                self._flush(final=True)
                if self._groups or self._file_count == 0:
                    self._submit_file()  # 행이 없어도 스키마를 담은 파일 하나는 남긴다
            for written in self._files:
                if exc_type is None:
                    written.result()  # 쓰기 스레드의 오류를 여기서 낸다
                else:
                    written.cancel()
        finally:
            self._pool.shutdown(wait=True)

    def write(self, batch: pa.RecordBatch) -> None:
        if self.sort_column is not None:
            self._sort_check.observe(batch.column(self.sort_column))
        self._pending.append(batch)
        self._pending_rows += batch.num_rows
        if self._pending_rows >= self.row_group_rows:
            self._flush(final=False)

    def _flush(self, final: bool) -> None:
        """모인 행을 로우그룹으로 나눈다. final이 아니면 로우그룹 하나가 안 되는 나머지는 남긴다."""
        if not self._pending_rows:
            return
        table = pa.Table.from_batches(self._pending, schema=self.schema)
        size = self.row_group_rows
        whole = table.num_rows if final else table.num_rows // size * size
        for offset in range(0, whole, size):
            group = table.slice(offset, min(size, whole - offset))
            self._groups.append(group)
            self._group_bytes += group.nbytes
            if self._group_bytes >= self.file_bytes:
                self._submit_file()
        rest = table.slice(whole)
        self._pending = rest.to_batches()
        self._pending_rows = rest.num_rows

    def _submit_file(self) -> None:
        """모은 로우그룹을 다음 파일로 쓰게 넘긴다. 쓰는 중인 파일이 꽉 찼으면 기다린다."""
        assert self._pool is not None
        for written in self._files:
            if written.done() and written.exception() is not None:
                raise written.exception()  # type: ignore[misc]
        groups, index = self._groups, self._file_count
        self._groups, self._group_bytes = [], 0
        self._file_count += 1
        self._writing.acquire()
        try:
            written = self._pool.submit(self._write_file, index, groups)
        except BaseException:
            self._writing.release()
            raise
        written.add_done_callback(lambda _: self._writing.release())
        self._files.append(written)

    def _write_file(self, index: int, groups: list[pa.Table]) -> None:
        path = self.target_dir / f"part.{index}.parquet"
        with pq.ParquetWriter(path, self.schema, **parquet_write_options(self.schema)) as writer:
            for group in groups:
                writer.write_table(group, row_group_size=self.row_group_rows)


class SortCheck:
    """차례로 본 값들이 오름차순인지 (결측은 맨 뒤에만 있어야 한다).

    시간·정수는 원래 정수 값으로 비교한다. 정규 좌표(float64)로 바꾸면 나노초 차이가 뭉개져
    정렬되지 않은 원본을 정렬됐다고 볼 수 있다.
    """

    def __init__(self) -> None:
        self.is_sorted = True
        self._last: int | float | None = None
        self._seen_missing = False

    def observe(self, values: pa.Array | pa.ChunkedArray) -> None:
        if not self.is_sorted or len(values) == 0:
            return
        keys, is_valid = _sort_keys(values)
        if self._seen_missing and is_valid.any():
            self.is_sorted = False
            return
        if not is_valid.all():
            first_missing = int(np.argmin(is_valid))
            if is_valid[first_missing:].any():
                self.is_sorted = False
                return
            self._seen_missing = True
            keys = keys[:first_missing]
        if len(keys) == 0:
            return
        if (self._last is not None and keys[0] < self._last) or np.any(keys[1:] < keys[:-1]):
            self.is_sorted = False
            return
        self._last = keys[-1].item()


def _sort_keys(values: pa.Array | pa.ChunkedArray) -> tuple[np.ndarray, np.ndarray]:
    """정렬 비교용 (키 배열, 유효 여부). 시간은 나노초 int64, 정수는 int64, 그 밖은 float64."""
    if isinstance(values, pa.ChunkedArray):
        values = values.combine_chunks()
    arrow_type = values.type
    if pa.types.is_date(arrow_type):
        values = values.cast(pa.timestamp("ns"))
        arrow_type = values.type
    if pa.types.is_timestamp(arrow_type) or pa.types.is_integer(arrow_type):
        as_int = values.cast(pa.int64())
        is_valid = np.asarray(as_int.is_valid())
        return np.asarray(as_int.fill_null(0)), is_valid
    floats = canonical_from_arrow(values)
    return floats, ~np.isnan(floats)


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
                **parquet_write_options(table.schema),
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
            # pre_buffer=False: 기본값(pyarrow 26+)이면 파일 전체를 메모리에 쌓는다
            parquet = pq.ParquetFile(path, pre_buffer=False)
            for batch in parquet.iter_batches(batch_size=SORT_BATCH_ROWS):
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
    check = SortCheck()
    for path in data_files(data_dir):
        check.observe(pq.read_table(path, columns=[column]).column(column))
        if not check.is_sorted:
            return False
    return True


def _is_axis_candidate(values: pd.Series) -> bool:
    if pd.api.types.is_bool_dtype(values):
        return False
    return bool(
        pd.api.types.is_numeric_dtype(values) or pd.api.types.is_datetime64_any_dtype(values)
    )
