"""표본으로 컬럼마다 무엇으로 바꿀지 정하고(ColumnPlan), 모든 배치에 같은 변환을 한다.

모든 인제스트 경로(업로드, 원격 커넥터, ClickHouse)가 upload._store_dataset에서 이 계획을 쓴다.
감지는 앞쪽 표본(SAMPLE_ROWS행)으로 한 번만 하고, 배치마다 같은 변환을 해 스키마가 고정된다.

컬럼마다 (먼저 맞는 것 하나)
1. 사용자가 time_column으로 지정한 컬럼: 가장 많이 읽히는 시간 형식으로 바꾼다.
   하나도 못 읽으면 실패한다.
2. 시간 컬럼 감지 (time_columns.detect_time_column)
3. 글자로 적힌 숫자 (text_numbers.detect_number_format, 느슨한 원본만)
4. 그대로 둔다

날짜만 있는 컬럼 하나와 시각만 있는 컬럼 하나가 있고(느슨한 원본), 표본에서 두 컬럼의 결측
위치가 같으면 둘을 합친 시간 컬럼(`날짜 시간`)을 맨 앞에 더하고 정렬(x축) 컬럼으로 먼저 고른다.
원래 두 컬럼은 그대로 남긴다 (날짜는 시간으로, 시각은 글자로).
"""

import re
from dataclasses import dataclass

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc

from webchart.core.errors import DatasetProcessingError
from webchart.services.ingest.ingest_options import IngestOptions, IngestReport
from webchart.services.ingest.text_numbers import (
    NumberFormat,
    detect_number_format,
    parse_numbers,
)
from webchart.services.ingest.time_columns import (
    TimeColumn,
    detect_time_column,
    detect_time_of_day,
    force_time_column,
    time_of_day_nanos,
    to_timestamp,
)

_PLAIN_NUMBER = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")


@dataclass(frozen=True, slots=True)
class CombinedTime:
    """날짜 컬럼 + 시각 컬럼 → 새 시간 컬럼 `name` (맨 앞)."""

    name: str
    date_column: str
    clock_column: str
    clock_pattern: str  # time_columns.TIME_OF_DAY_PATTERNS 키


@dataclass(frozen=True, slots=True)
class ColumnPlan:
    """배치 변환 계획. apply는 배치마다 같은 스키마(output_schema)를 낸다."""

    numbers: dict[str, NumberFormat]
    times: list[TimeColumn]
    combined: CombinedTime | None
    preferred_sort_column: str | None
    na_values: list[str]

    def output_schema(self, schema: pa.Schema) -> pa.Schema:
        for name in self.numbers:
            schema = schema.set(schema.get_field_index(name), pa.field(name, pa.float64()))
        for column in self.times:
            index = schema.get_field_index(column.name)
            schema = schema.set(index, pa.field(column.name, column.arrow_type))
        if self.combined is not None:
            schema = schema.insert(0, pa.field(self.combined.name, pa.timestamp("ns")))
        return schema

    def apply(self, batch: pa.RecordBatch, report: IngestReport) -> pa.RecordBatch:
        """배치 하나를 바꾼다. 읽지 못한 값은 결측이 되고 그 수를 report에 더한다."""
        if not self.numbers and not self.times and self.combined is None:
            return batch
        arrays = list(batch.columns)
        names = list(batch.schema.names)
        for name, number_format in self.numbers.items():
            index = names.index(name)
            parsed, failed, example = parse_numbers(arrays[index], number_format, self.na_values)
            report.count_coerced(name, "숫자로", failed, example)
            arrays[index] = parsed
        for column in self.times:
            index = names.index(column.name)
            converted, failed, example = to_timestamp(arrays[index], column, self.na_values)
            report.count_coerced(column.name, "시간으로", failed, example)
            arrays[index] = converted
        if self.combined is not None:
            arrays.insert(0, self._combine(batch, arrays, names, report))
        return pa.RecordBatch.from_arrays(arrays, schema=self.output_schema(batch.schema))

    def _combine(
        self,
        batch: pa.RecordBatch,
        arrays: list[pa.Array],
        names: list[str],
        report: IngestReport,
    ) -> pa.Array:
        assert self.combined is not None
        dates = arrays[names.index(self.combined.date_column)]
        clock_raw = batch.column(names.index(self.combined.clock_column))
        date_nanos = pc.fill_null(dates.cast(pa.int64()), 0).to_numpy(zero_copy_only=False)
        clock_nanos, is_clock_valid = time_of_day_nanos(clock_raw, self.combined.clock_pattern)
        is_date_valid = dates.is_valid().to_numpy(zero_copy_only=False)
        is_valid = is_date_valid & is_clock_valid
        clock_missing = _is_missing(clock_raw, self.na_values)
        failed = is_date_valid & ~is_clock_valid & ~clock_missing
        if failed.any():
            example = str(clock_raw[int(np.argmax(failed))].as_py())
            report.count_coerced(self.combined.name, "시간으로", int(failed.sum()), example)
        nanos = np.where(is_valid, date_nanos + clock_nanos, 0)
        return pa.array(nanos, type=pa.int64(), mask=~is_valid).cast(pa.timestamp("ns"))


def plan_columns(
    sample: pa.Table,
    options: IngestOptions,
    report: IngestReport,
    *,
    is_loose: bool,
    decimal: str = ".",
) -> ColumnPlan:
    """표본으로 컬럼별 변환을 정하고, 정한 것을 report에 남긴다."""
    na_values = options.all_na_values
    numbers: dict[str, NumberFormat] = {}
    times: list[TimeColumn] = []
    forced = options.time_column
    if forced is not None:
        forced_column = _forced_time(sample, forced, options, na_values)
        if forced_column is not None:
            times.append(forced_column)
            report.note(forced_column.describe())

    if options.decimal is not None:
        decimal_order: tuple[str, ...] = (options.decimal,)
    else:
        decimal_order = (decimal, "," if decimal == "." else ".")
    for name in sample.column_names:
        if name == forced:
            continue
        values = sample.column(name).combine_chunks()
        # time_format은 time_column이 있으면 그 컬럼에만 쓴다
        time_format = options.time_format if forced is None else None
        column = detect_time_column(
            name, values, is_loose=is_loose, time_format=time_format, na_values=na_values
        )
        if column is not None:
            times.append(column)
            report.note(column.describe())
            continue
        if not is_loose or not _is_string(values.type):
            continue
        detected = detect_number_format(values, decimal_order, na_values)
        if detected is None:
            continue
        number_format, is_ambiguous = detected
        numbers[name] = number_format
        if not report.is_explained(name):
            report.note(_describe_number(name, values, number_format, is_ambiguous, na_values))

    combined = None
    if is_loose and forced is None:
        combined = _plan_combined(sample, times, numbers, na_values)
        if combined is not None:
            report.note(
                f"`{combined.date_column}`와 `{combined.clock_column}` 컬럼을 합쳐 "
                f"`{combined.name}` 시간 컬럼을 만들었다 (x축 정렬 기준)"
            )
    preferred = forced or (combined.name if combined is not None else None)
    return ColumnPlan(numbers, times, combined, preferred, na_values)


def _forced_time(
    sample: pa.Table, name: str, options: IngestOptions, na_values: list[str]
) -> TimeColumn | None:
    """time_column 옵션: 시간으로 바꿀 방법. 이미 timestamp면 None(바꿀 것 없음)."""
    if name not in sample.column_names:
        raise DatasetProcessingError(f"time_column '{name}'이 데이터에 없다")
    values = sample.column(name).combine_chunks()
    if pa.types.is_timestamp(values.type):
        return None
    column, _ = force_time_column(name, values, options.time_format, na_values)
    if column is None:
        example = next((v for v in values.to_pylist() if v not in (None, "")), None)
        raise DatasetProcessingError(
            f"time_column '{name}'의 값을 시간으로 읽지 못했다 (예: {example!r}). "
            "time_format 옵션(예: %d/%m/%Y %H:%M, epoch_ms)으로 형식을 준다"
        )
    return column


def _plan_combined(
    sample: pa.Table,
    times: list[TimeColumn],
    numbers: dict[str, NumberFormat],
    na_values: list[str],
) -> CombinedTime | None:
    date_columns = [column.name for column in times if column.is_date_only]
    time_names = {column.name for column in times}
    clocks = []
    for name in sample.column_names:
        if name in time_names or name in numbers:
            continue
        key = detect_time_of_day(sample.column(name).combine_chunks(), na_values)
        if key is not None:
            clocks.append((name, key))
    if len(date_columns) != 1 or len(clocks) != 1:
        return None
    date_name = date_columns[0]
    clock_name, clock_key = clocks[0]
    date_missing = _is_missing(sample.column(date_name).combine_chunks(), na_values)
    clock_missing = _is_missing(sample.column(clock_name).combine_chunks(), na_values)
    if not np.array_equal(date_missing, clock_missing):
        return None
    name = f"{date_name} {clock_name}"
    while name in sample.column_names:
        name += "_"
    return CombinedTime(name, date_name, clock_name, clock_key)


def _describe_number(
    name: str,
    values: pa.Array,
    number_format: NumberFormat,
    is_ambiguous: bool,
    na_values: list[str],
) -> str:
    present = [str(v).strip() for v in values.drop_null().to_pylist()]
    present = [v for v in present if v not in na_values]
    # 예는 표기를 바꿔야 했던 값(쉼표·기호·공백이 있는 값)을 먼저 보인다
    unusual = [v for v in present if not _PLAIN_NUMBER.match(v)]
    example = (unusual or present or [""])[0]
    text = (
        f"`{name}` 컬럼의 글자 숫자(예: {example!r})를 숫자로 바꿨다 ({number_format.describe()})"
    )
    if is_ambiguous:
        text += (
            f". 두 가지로 읽혀 소수점을 '{number_format.decimal}'로 보았다 "
            "(다르면 decimal 옵션을 준다)"
        )
    return text


def _is_string(arrow_type: pa.DataType) -> bool:
    return pa.types.is_string(arrow_type) or pa.types.is_large_string(arrow_type)


def _is_missing(values: pa.Array, na_values: list[str]) -> np.ndarray:
    """결측이거나 결측 표기인 칸."""
    if _is_string(values.type):
        trimmed = pc.utf8_trim_whitespace(values)
        is_na = pc.is_in(trimmed, value_set=pa.array(na_values, pa.string()))
        missing = pc.or_(pc.is_null(trimmed), pc.fill_null(is_na, True))
    else:
        missing = values.is_null()
    return pc.fill_null(missing, True).to_numpy(zero_copy_only=False)
