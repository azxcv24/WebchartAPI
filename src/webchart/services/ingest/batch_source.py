"""원본 파일을 스키마가 고정된 Arrow 배치로 하나씩 읽는다 (인제스트 메모리 일정).

이전에는 Dask로 읽고 128MB 파티션으로 다시 나눠 썼다. Dask는 스레드마다 파티션을 메모리에
올려 10억 행(20GB) 인제스트의 최대 RSS가 20GB였다. 여기서는 배치를 하나씩 읽어 바로 쓰므로
메모리가 원본 크기와 무관하다.

형식은 확장자보다 내용으로 정한다: Parquet(`PAR1`)·xlsx(zip) 시그니처가 있으면 그 형식이고,
`.txt`는 첫 글자가 `[`·`{`면 JSON, 아니면 텍스트 표다. 확장자와 다르게 읽었으면 기록한다.

형식별 규칙 (이전 Dask 경로와 같은 표가 되게 했다)
- 텍스트 표(CSV·TSV·TXT): 인코딩·구분자·제목 줄·헤더를 표본으로 추측한다 (text_layout.py).
  첫 블록(READ_BLOCK_BYTES)으로 타입을 추론해 스키마를 고정한다.
  - 정수는 float64로 읽는다. 이전 `assume_missing=True`와 같고, 뒤쪽 블록에 소수나 결측이
    나와도 타입이 바뀌지 않는다.
  - 첫 블록에서 값이 모두 비어 있는 컬럼도 float64다 (pandas와 같다).
  - 시간처럼 보이는 문자열은 문자열로 둔다. 시간 컬럼인지는 time_columns가 판단한다.
  - 헤더의 빈 이름·중복 이름은 pandas처럼 `Unnamed: {i}`, `a.1`로 바꾼다. 헤더가 없으면 col_1….
  - 결측 표기(DEFAULT_NA_VALUES + na_values 옵션)는 숫자 컬럼에서 결측이 된다.
- JSON: JSON Lines, 최상위 객체 배열(스트리밍), 작은 열 객체 (json_layout.py).
  첫 블록에 없던 필드는 버린다.
- Parquet: 파일 스키마 그대로 읽는다. pandas가 쓴 인덱스 컬럼은 뺀다 (이전 `write_index=False`).
- xlsx: 첫 번째로 비어 있지 않은 시트를 통째로 읽는다 (청크 단위로 파싱할 수 없어 업로드 상한이
  따로 작다). 앞의 제목 줄을 건너뛰고 헤더 줄을 찾는다.
"""

import datetime as dt
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.csv as pacsv
import pyarrow.json as pajson
import pyarrow.parquet as pq

from webchart.config import settings
from webchart.core.errors import DatasetProcessingError, FileTooLargeError, UnsupportedFormatError
from webchart.services.ingest.ingest_options import IngestOptions, IngestReport
from webchart.services.ingest.json_layout import JsonArrayLines, sniff_json_shape
from webchart.services.ingest.text_layout import (
    MAX_TITLE_LINES,
    count_title_rows,
    looks_like_header,
    sniff_text_layout,
)

# CSV·JSON을 읽는 블록 크기. 타입 추론도 첫 블록으로 한다.
READ_BLOCK_BYTES = 16 << 20
# Parquet·메모리 표를 나누는 배치 크기 (행)
READ_BATCH_ROWS = 1 << 17

_TEXT_SUFFIXES = (".csv", ".tsv", ".txt")
_JSON_SUFFIXES = (".json", ".jsonl", ".ndjson")
_PARQUET_MAGIC = b"PAR1"
_ZIP_MAGIC = b"PK\x03\x04"


@dataclass(frozen=True, slots=True)
class BatchSource:
    """스키마가 고정된 배치 흐름. 모든 배치의 스키마가 `schema`와 같다.

    - `is_loose`: 타입 정보가 없는 원본(텍스트·JSON·엑셀). 이런 원본에서만 글자로 적힌 숫자,
      epoch, 비표준 시간 형식까지 추측한다. Parquet·DB 결과는 만든 쪽이 정한 타입을 믿는다.
    - `decimal`: 글자로 적힌 숫자에서 먼저 시도할 소수점 (`;` 구분 파일이면 ",")
    """

    schema: pa.Schema
    batches: Iterator[pa.RecordBatch]
    is_loose: bool = False
    decimal: str = "."


def open_batches(
    path: Path,
    options: IngestOptions | None = None,
    report: IngestReport | None = None,
    text_columns: frozenset[str] = frozenset(),
) -> BatchSource:
    """원본 파일을 형식에 맞게 배치로 연다.

    text_columns: 텍스트 표에서 타입 추론과 관계없이 문자열로 읽을 컬럼. 첫 블록 뒤에 숫자가
    아닌 값이 나와 숫자로 읽기에 실패한 컬럼을 다시 읽을 때 쓴다 (upload.convert_to_parquet).
    """
    options = options or IngestOptions()
    report = report or IngestReport()
    kind = _detect_format(path, report)
    if kind == "text":
        default_delimiter = "\t" if path.suffix.lower() == ".tsv" else ","
        return _text_table(path, default_delimiter, options, report, text_columns)
    if kind == "parquet":
        return _parquet(path)
    if kind == "json":
        return _json(path, report)
    return _excel(path, options, report)


def table_batches(table: "pa.Table | pd.DataFrame", is_loose: bool = False) -> BatchSource:
    """메모리에 있는 표를 배치로 나눈다 (ClickHouse 결과, xlsx, 작은 JSON 객체)."""
    if isinstance(table, pd.DataFrame):
        table = pa.Table.from_pandas(table, preserve_index=False)
    table = table.replace_schema_metadata(None)
    return BatchSource(
        table.schema, iter(table.to_batches(max_chunksize=READ_BATCH_ROWS)), is_loose=is_loose
    )


def _detect_format(path: Path, report: IngestReport) -> str:
    """text | json | parquet | xlsx. 시그니처가 확장자보다 우선한다."""
    suffix = path.suffix.lower()
    if suffix not in (*_TEXT_SUFFIXES, *_JSON_SUFFIXES, ".parquet", ".xlsx"):
        raise UnsupportedFormatError(suffix)
    with open(path, "rb") as file:
        head = file.read(64)
    if head.startswith(_PARQUET_MAGIC):
        kind = "parquet"
    elif head.startswith(_ZIP_MAGIC):
        kind = "xlsx"
    elif suffix in _JSON_SUFFIXES:
        kind = "json"
    elif suffix == ".txt" and head.removeprefix(b"\xef\xbb\xbf").lstrip()[:1] in (b"[", b"{"):
        kind = "json"
    elif suffix in _TEXT_SUFFIXES:
        kind = "text"
    else:
        kind = suffix.lstrip(".")  # 시그니처가 없지만 확장자대로 읽어 본다 (읽다가 실패한다)

    expected = {".parquet": "parquet", ".xlsx": "xlsx"}.get(suffix)
    if suffix in _TEXT_SUFFIXES and kind in ("parquet", "xlsx"):
        expected = "text"
    if expected is not None and expected != kind:
        report.note(f"확장자는 {suffix}지만 내용이 {kind}라 {kind}로 읽었다")
        if kind == "xlsx":
            # 확장자로 거른 xlsx 크기 상한(통째로 메모리에 올린다)을 이름만 바꿔 피하지 못하게
            limit = min(settings.max_upload_size, settings.max_xlsx_upload_size)
            size = path.stat().st_size
            if size > limit:
                raise FileTooLargeError(size, limit)
    return kind


def _text_table(
    path: Path,
    default_delimiter: str,
    options: IngestOptions,
    report: IngestReport,
    text_columns: frozenset[str],
) -> BatchSource:
    layout = sniff_text_layout(path, options, default_delimiter, report)
    parse = pacsv.ParseOptions(delimiter=layout.delimiter)
    convert_options = {"null_values": options.all_na_values, "decimal_point": layout.decimal}
    probe_read = pacsv.ReadOptions(
        block_size=READ_BLOCK_BYTES,
        encoding=layout.encoding,
        skip_rows=layout.skip_rows,
        autogenerate_column_names=not layout.has_header,
    )
    with pacsv.open_csv(
        path,
        read_options=probe_read,
        parse_options=parse,
        convert_options=pacsv.ConvertOptions(**convert_options),
    ) as probe:
        inferred = probe.schema

    if layout.has_header:
        names = _pandas_style_names(inferred.names)
    else:
        names = [f"col_{index + 1}" for index in range(len(inferred))]
    read = pacsv.ReadOptions(
        block_size=READ_BLOCK_BYTES,
        encoding=layout.encoding,
        skip_rows=layout.skip_rows + (1 if layout.has_header else 0),
        column_names=names,
    )
    column_types = {
        name: pa.string() if name in text_columns else _stable_type(field.type)
        for name, field in zip(names, inferred, strict=True)
    }
    convert = pacsv.ConvertOptions(column_types=column_types, **convert_options)
    reader = pacsv.open_csv(path, read_options=read, parse_options=parse, convert_options=convert)
    decimal = "," if layout.decimal == "," or layout.delimiter == ";" else "."
    if options.decimal is not None:
        decimal = options.decimal
    return BatchSource(reader.schema, iter(reader), is_loose=True, decimal=decimal)


def _json(path: Path, report: IngestReport) -> BatchSource:
    """JSON Lines·최상위 배열(스트리밍)·작은 객체."""
    shape = sniff_json_shape(path)
    if shape.kind == "object":
        return _json_object(shape.records, report)

    def open_stream() -> "JsonArrayLines | Path":
        return JsonArrayLines(path) if shape.kind == "array" else path

    if shape.kind == "array":
        report.note("JSON 배열을 행으로 읽었다")
    elif shape.kind == "multiline":
        report.note("여러 줄에 걸친 JSON 객체를 행으로 읽었다")
    read = pajson.ReadOptions(block_size=READ_BLOCK_BYTES)
    is_multiline = shape.kind == "multiline"
    with pajson.open_json(
        open_stream(),
        read_options=read,
        parse_options=pajson.ParseOptions(newlines_in_values=is_multiline),
    ) as probe:
        inferred = probe.schema
    explicit = pa.schema([pa.field(f.name, _stable_type(f.type)) for f in inferred])
    parse = pajson.ParseOptions(
        explicit_schema=explicit,
        unexpected_field_behavior="ignore",
        newlines_in_values=is_multiline,
    )
    reader = pajson.open_json(open_stream(), read_options=read, parse_options=parse)
    return BatchSource(reader.schema, iter(reader), is_loose=True)


def _json_object(records: dict[str, object], report: IngestReport) -> BatchSource:
    """작은 JSON 객체를 표로 (열 객체 또는 객체 배열 하나를 감싼 객체)."""
    try:
        if "columns" in records:
            table = pa.Table.from_pydict(records["columns"])
            report.note("JSON 열 객체({컬럼: [값...]})를 표로 읽었다")
        else:
            table = pa.Table.from_pylist(records["rows"])
            report.note(f"JSON 객체의 `{records['key']}` 배열을 행으로 읽었다")
    except (pa.ArrowInvalid, pa.ArrowTypeError) as error:
        raise DatasetProcessingError(f"JSON 값의 타입이 섞여 표로 만들 수 없다: {error}") from error
    stable = pa.schema([pa.field(f.name, _stable_type(f.type)) for f in table.schema])
    return table_batches(table.cast(stable), is_loose=True)


def _excel(path: Path, options: IngestOptions, report: IngestReport) -> BatchSource:
    """첫 번째로 비어 있지 않은 시트를 읽고, 제목 줄을 건너뛰어 헤더를 찾는다."""
    grid: pd.DataFrame | None = None
    with pd.ExcelFile(path) as book:
        for index, sheet in enumerate(book.sheet_names):
            candidate = book.parse(sheet, header=None, dtype=object)
            candidate = candidate.dropna(how="all").dropna(axis=1, how="all")
            if not candidate.empty:
                grid = candidate.reset_index(drop=True)
                if index > 0:
                    report.note(f"엑셀 앞 시트가 비어 있어 '{sheet}' 시트를 읽었다")
                break
    if grid is None:
        raise DatasetProcessingError("엑셀 파일에 데이터가 있는 시트가 없다")

    cells = [[_excel_cell_text(value) for value in row] for row in grid.itertuples(index=False)]
    if options.skip_rows is not None:
        start = min(options.skip_rows, len(cells))
    else:
        start = count_title_rows(cells[: MAX_TITLE_LINES + 50])
        if start:
            report.note(f"엑셀 앞의 {start}줄(제목 등)을 건너뛰었다")
    body = grid.iloc[start:]
    if options.has_header is not None:
        has_header = options.has_header
    elif start < len(cells):
        has_header = looks_like_header(cells[start], cells[start + 1 : start + 51])
    else:
        has_header = True
    if has_header and not body.empty:
        names = _pandas_style_names([_excel_cell_text(value) for value in body.iloc[0]])
        body = body.iloc[1:]
    else:
        names = [f"col_{index + 1}" for index in range(body.shape[1])]
        if options.has_header is None:
            report.note(
                f"엑셀 첫 줄이 헤더가 아니라고 보고 컬럼 이름을 col_1~col_{len(names)}로 붙였다"
            )
    body = body.set_axis(names, axis=1).reset_index(drop=True)
    return table_batches(_excel_frame(body), is_loose=True)


def _excel_cell_text(value: object) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _excel_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """셀 값이 섞인 object 컬럼을 Arrow로 옮길 수 있는 타입으로.

    숫자뿐이면 숫자, 날짜·시각뿐이면 datetime, 섞여 있으면 문자열로 둔다 (글자로 적힌 숫자·시간은
    이후 column_plan이 판단한다).
    """
    converted: dict[str, pd.Series] = {}
    for name in frame.columns:
        column = frame[name]
        present = column.dropna()
        if present.empty:
            converted[name] = pd.Series([None] * len(column), dtype="float64")
        elif all(isinstance(v, int | float) and not isinstance(v, bool) for v in present):
            converted[name] = pd.to_numeric(column, errors="coerce").astype("float64")
        elif all(isinstance(v, dt.datetime | dt.date) for v in present):
            converted[name] = pd.to_datetime(column, errors="coerce")
        elif all(isinstance(v, bool) for v in present):
            converted[name] = column.astype("boolean")
        else:
            converted[name] = column.map(lambda v: None if pd.isna(v) else _excel_cell_text(v))
    return pd.DataFrame(converted)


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
