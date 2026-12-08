"""원본 파일을 스키마가 고정된 Arrow 배치로 하나씩 읽는다 (인제스트 메모리 일정).

이전에는 Dask로 읽고 128MB 파티션으로 다시 나눠 썼다. Dask는 스레드마다 파티션을 메모리에
올려 10억 행(20GB) 인제스트의 최대 RSS가 20GB였다. 여기서는 배치를 하나씩 읽어 바로 쓰므로
메모리가 원본 크기와 무관하다.

형식별 규칙 (이전 Dask 경로와 같은 표가 되게 했다)
- CSV·TSV·JSON Lines: 첫 블록(READ_BLOCK_BYTES)으로 타입을 추론해 스키마를 고정한다.
  - 정수는 float64로 읽는다. 이전 `assume_missing=True`와 같고, 뒤쪽 블록에 소수나 결측이
    나와도 타입이 바뀌지 않는다.
  - 첫 블록에서 값이 모두 비어 있는 컬럼도 float64다 (pandas와 같다).
  - 시간처럼 보이는 문자열은 문자열로 둔다. 시간 컬럼인지는 time_columns가 판단한다.
  - CSV 헤더의 빈 이름·중복 이름은 pandas처럼 `Unnamed: {i}`, `a.1`로 바꾼다.
  - JSON에서 첫 블록에 없던 필드는 버린다.
- Parquet: 파일 스키마 그대로 읽는다. pandas가 쓴 인덱스 컬럼은 뺀다 (이전 `write_index=False`).
- xlsx: 시트 전체를 읽는다 (청크 단위로 파싱할 수 없어 업로드 상한이 따로 작다).
"""

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.csv as pacsv
import pyarrow.json as pajson
import pyarrow.parquet as pq

from webchart.core.errors import UnsupportedFormatError

# CSV·JSON을 읽는 블록 크기. 타입 추론도 첫 블록으로 한다.
READ_BLOCK_BYTES = 16 << 20
# Parquet·메모리 표를 나누는 배치 크기 (행)
READ_BATCH_ROWS = 1 << 17


@dataclass(frozen=True, slots=True)
class BatchSource:
    """스키마가 고정된 배치 흐름. 모든 배치의 스키마가 `schema`와 같다."""

    schema: pa.Schema
    batches: Iterator[pa.RecordBatch]


def open_batches(path: Path) -> BatchSource:
    """원본 파일을 형식(확장자)에 맞게 배치로 연다."""
    suffix = path.suffix.lower()
    if suffix in (".csv", ".tsv"):
        return _csv(path, "\t" if suffix == ".tsv" else ",")
    if suffix == ".parquet":
        return _parquet(path)
    if suffix == ".json":
        return _json_lines(path)
    if suffix == ".xlsx":
        return table_batches(pa.Table.from_pandas(pd.read_excel(path), preserve_index=False))
    raise UnsupportedFormatError(suffix)


def table_batches(table: "pa.Table | pd.DataFrame") -> BatchSource:
    """메모리에 있는 표를 배치로 나눈다 (ClickHouse 결과, xlsx)."""
    if isinstance(table, pd.DataFrame):
        table = pa.Table.from_pandas(table, preserve_index=False)
    table = table.replace_schema_metadata(None)
    return BatchSource(table.schema, iter(table.to_batches(max_chunksize=READ_BATCH_ROWS)))


def _csv(path: Path, delimiter: str) -> BatchSource:
    parse = pacsv.ParseOptions(delimiter=delimiter)
    read = pacsv.ReadOptions(block_size=READ_BLOCK_BYTES)
    with pacsv.open_csv(path, read_options=read, parse_options=parse) as probe:
        inferred = probe.schema

    names = _pandas_style_names(inferred.names)
    if names != inferred.names:
        read = pacsv.ReadOptions(block_size=READ_BLOCK_BYTES, column_names=names, skip_rows=1)
    convert = pacsv.ConvertOptions(
        column_types={name: _stable_type(f.type) for name, f in zip(names, inferred, strict=True)}
    )
    reader = pacsv.open_csv(path, read_options=read, parse_options=parse, convert_options=convert)
    return BatchSource(reader.schema, iter(reader))


def _json_lines(path: Path) -> BatchSource:
    """줄마다 객체 하나인 JSON (이전 Dask `read_json`의 기본 형식)."""
    read = pajson.ReadOptions(block_size=READ_BLOCK_BYTES)
    with pajson.open_json(path, read_options=read) as probe:
        inferred = probe.schema
    explicit = pa.schema([pa.field(f.name, _stable_type(f.type)) for f in inferred])
    parse = pajson.ParseOptions(explicit_schema=explicit, unexpected_field_behavior="ignore")
    reader = pajson.open_json(path, read_options=read, parse_options=parse)
    return BatchSource(reader.schema, iter(reader))


def _parquet(path: Path) -> BatchSource:
    # pre_buffer=False: pyarrow 26부터 기본값이 True인데, 그러면 iter_batches가 읽은 컬럼 청크를
    # 끝까지 들고 있어 메모리가 파일 크기만큼 는다 (10억 행 20GB 원본에서 최대 RSS 20GB).
    parquet = pq.ParquetFile(path, pre_buffer=False)
    schema = parquet.schema_arrow
    index_columns = _pandas_index_columns(schema)
    columns = [name for name in schema.names if name not in index_columns]
    batches = parquet.iter_batches(batch_size=READ_BATCH_ROWS, columns=columns)
    kept = pa.schema([schema.field(name) for name in columns])
    return BatchSource(kept, (batch.replace_schema_metadata(None) for batch in batches))


def _pandas_index_columns(schema: pa.Schema) -> set[str]:
    """pandas가 Parquet에 저장한 인덱스 컬럼 이름 (RangeIndex는 컬럼이 없어 빠진다)."""
    pandas_meta = schema.pandas_metadata or {}
    return {name for name in pandas_meta.get("index_columns", []) if isinstance(name, str)}


def _stable_type(arrow_type: pa.DataType) -> pa.DataType:
    """첫 블록에서 추론한 타입을 뒤쪽 블록에서도 깨지지 않을 타입으로 바꾼다."""
    if pa.types.is_integer(arrow_type) or pa.types.is_null(arrow_type):
        return pa.float64()
    if pa.types.is_temporal(arrow_type):
        return pa.string()  # 시간 컬럼 판단·변환은 time_columns가 한다
    return arrow_type


def _pandas_style_names(names: list[str]) -> list[str]:
    """빈 이름은 `Unnamed: {i}`, 중복 이름은 `a.1`, `a.2`로 (pandas read_csv와 같다)."""
    result: list[str] = []
    used: set[str] = set()
    suffixes: dict[str, int] = {}
    for index, raw in enumerate(names):
        base = raw or f"Unnamed: {index}"
        name = base
        while name in used:
            suffixes[base] = suffixes.get(base, 0) + 1
            name = f"{base}.{suffixes[base]}"
        used.add(name)
        result.append(name)
    return result
