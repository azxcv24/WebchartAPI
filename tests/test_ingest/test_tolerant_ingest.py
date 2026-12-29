"""대충 만든 파일도 받는 인제스트: 끝에서 끝까지 (convert_to_parquet → 저장된 표·메타데이터).

각 테스트는 작은 파일을 직접 만들어 넣고, 컬럼 분류(kind), 저장된 값, ingest_notes를 본다.
"""

import datetime as dt
import json

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from webchart.config import settings
from webchart.core.errors import DatasetProcessingError, FileTooLargeError
from webchart.infrastructure.raw_store import data_files
from webchart.models.dataset import ColumnKind
from webchart.services.ingest import batch_source
from webchart.services.ingest.ingest_options import IngestOptions
from webchart.services.ingest.upload import convert_to_parquet


def _ingest(tmp_data_dir, name: str, content: "str | bytes", suffix=".csv", options=None, **kw):
    path = tmp_data_dir / "uploads" / f"{name}{suffix}"
    if isinstance(content, str):
        path.write_bytes(content.encode(kw.get("encoding", "utf-8")))
    else:
        path.write_bytes(content)
    return convert_to_parquet(path, name, options=options)


def _stored(dataset_id: str) -> pd.DataFrame:
    data_dir = settings.data_dir / "datasets" / dataset_id / "data"
    return pa.concat_tables(pq.read_table(path) for path in data_files(data_dir)).to_pandas()


def _kinds(meta) -> dict[str, ColumnKind]:
    return {column.name: column.kind for column in meta.columns}


def test_cp949_csv(tmp_data_dir):
    text = "날짜,온도,지역\n2024-01-01,1.5,서울\n2024-01-02,2.5,부산\n"
    meta = _ingest(tmp_data_dir, "cp949", text, encoding="cp949")

    assert _kinds(meta) == {
        "날짜": ColumnKind.TIME,
        "온도": ColumnKind.NUMERIC,
        "지역": ColumnKind.OTHER,
    }
    assert _stored("cp949")["지역"].tolist() == ["서울", "부산"]
    assert "인코딩 CP949(EUC-KR)로 읽었다" in meta.ingest_notes


def test_semicolon_with_decimal_comma_and_thousands_dots(tmp_data_dir):
    text = "Datum;Wert;Name\n13.01.2024;1,5;a\n14.01.2024;2,25;b\n15.01.2024;1.234,5;c\n"
    meta = _ingest(tmp_data_dir, "eu", text)

    stored = _stored("eu")
    assert _kinds(meta)["Wert"] is ColumnKind.NUMERIC
    assert stored["Wert"].tolist() == [1.5, 2.25, 1234.5]
    assert stored["Datum"].tolist() == [pd.Timestamp(f"2024-01-{d}") for d in (13, 14, 15)]
    assert "구분자를 ';'로 읽었다" in meta.ingest_notes
    assert "소수점을 ','로 읽었다" in meta.ingest_notes


def test_no_header(tmp_data_dir):
    meta = _ingest(tmp_data_dir, "nohead", "2024-01-01 00:00,1.5\n2024-01-01 00:01,2.5\n")

    assert _kinds(meta) == {"col_1": ColumnKind.TIME, "col_2": ColumnKind.NUMERIC}
    assert meta.row_count == 2  # 첫 줄도 데이터다
    assert meta.sort_column == "col_1"


def test_title_rows_before_header(tmp_data_dir):
    text = "월간 센서 보고서\n작성: 품질팀\n\nts,v\n2024-01-01,1\n2024-01-02,2\n"
    meta = _ingest(tmp_data_dir, "title", text)

    assert _kinds(meta) == {"ts": ColumnKind.TIME, "v": ColumnKind.NUMERIC}
    assert meta.row_count == 2
    assert "앞의 3줄(제목 등)을 건너뛰었다" in meta.ingest_notes


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        (["2024년 1월 2일", "2024년 1월 3일"], ["2024-01-02", "2024-01-03"]),
        (["2024-01-02 오후 3:04:05", "2024-01-02 오후 3:04:06"], ["2024-01-02 15:04:05", None]),
        (["2024. 1. 2. 오전 9:00:00", "2024. 1. 2. 오전 9:00:01"], ["2024-01-02 09:00", None]),
        (["01/13/2024", "01/14/2024"], ["2024-01-13", "2024-01-14"]),  # 미국식
        (["13/01/2024", "14/01/2024"], ["2024-01-13", "2024-01-14"]),  # 유럽식
        (["20240102 130000", "20240102 130001"], ["2024-01-02 13:00:00", None]),
    ],
)
def test_non_iso_dates(tmp_data_dir, values, expected):
    rows = "\n".join(f"{value},{index}" for index, value in enumerate(values))
    meta = _ingest(tmp_data_dir, "dates", f"when,v\n{rows}\n")

    stored = _stored("dates")
    assert _kinds(meta)["when"] is ColumnKind.TIME
    assert stored["when"].iloc[0] == pd.Timestamp(expected[0])
    if expected[1] is not None:
        assert stored["when"].iloc[1] == pd.Timestamp(expected[1])
    assert any(note.startswith("`when` 컬럼을 시간으로 바꿨다") for note in meta.ingest_notes)


def test_compact_integer_dates_and_epoch_ms(tmp_data_dir):
    text = "date,ts,v\n20240102,1704164645000,1\n20240103,1704164646000,2\n"
    meta = _ingest(tmp_data_dir, "numeric-time", text)

    stored = _stored("numeric-time")
    assert _kinds(meta) == {
        "date": ColumnKind.TIME,
        "ts": ColumnKind.TIME,
        "v": ColumnKind.NUMERIC,
    }
    assert stored["date"].iloc[0] == pd.Timestamp("2024-01-02")
    assert stored["ts"].iloc[0] == pd.Timestamp("2024-01-02 03:04:05", tz="UTC")
    ts = next(column for column in meta.columns if column.name == "ts")
    assert ts.timezone == "UTC"
    assert any("epoch 밀리초" in note for note in meta.ingest_notes)


def test_numbers_written_as_text(tmp_data_dir):
    text = 'item,amount,ratio\na,"1,234.5",12.5%\nb,"12,000",3%\nc,-,7.25 %\n'
    meta = _ingest(tmp_data_dir, "text-numbers", text)

    stored = _stored("text-numbers")
    assert _kinds(meta)["amount"] is ColumnKind.NUMERIC
    assert stored["amount"].tolist()[:2] == [1234.5, 12000.0]
    assert np.isnan(stored["amount"].iloc[2])  # '-'는 결측 표기다
    assert stored["ratio"].tolist() == [12.5, 3.0, 7.25]
    assert any("`amount` 컬럼의 글자 숫자" in note for note in meta.ingest_notes)


def test_codes_with_leading_zeros_stay_strings(tmp_data_dir):
    meta = _ingest(
        tmp_data_dir, "codes", '{"zip": "01234", "v": 1}\n{"zip": "12345", "v": 2}\n', ".json"
    )
    assert _kinds(meta)["zip"] is ColumnKind.OTHER
    assert _stored("codes")["zip"].tolist() == ["01234", "12345"]


def test_late_non_numeric_value_does_not_fail_the_ingest(tmp_data_dir, monkeypatch):
    """첫 블록 뒤에 숫자가 아닌 값이 나오면 그 컬럼을 문자열로 다시 읽어 값마다 바꾼다."""
    monkeypatch.setattr(batch_source, "READ_BLOCK_BYTES", 4096)
    lines = ["x,y"] + [f"{i},{i * 0.5}" for i in range(3_000)] + ["3000,오류"]
    meta = _ingest(tmp_data_dir, "late", "\n".join(lines) + "\n")

    stored = _stored("late")
    assert meta.row_count == 3_001
    assert _kinds(meta)["y"] is ColumnKind.NUMERIC
    assert stored["y"].iloc[10] == 5.0
    assert np.isnan(stored["y"].iloc[-1])
    assert any("뒤에 다른 값(예: '오류')" in note for note in meta.ingest_notes)
    assert "`y` 컬럼의 값 1개는 숫자로 읽지 못해 결측으로 두었다 (예: '오류')" in meta.ingest_notes


def test_date_and_time_columns_are_combined(tmp_data_dir):
    text = "날짜,시간,값\n2024-01-03,09:00:00,3\n2024-01-02,13:00:00,1\n2024-01-02,13:00:01,2\n"
    meta = _ingest(tmp_data_dir, "combo", text)

    stored = _stored("combo")
    assert meta.sort_column == "날짜 시간"
    assert list(stored.columns) == ["날짜 시간", "날짜", "시간", "값"]
    assert stored["날짜 시간"].tolist() == [
        pd.Timestamp("2024-01-02 13:00:00"),
        pd.Timestamp("2024-01-02 13:00:01"),
        pd.Timestamp("2024-01-03 09:00:00"),
    ]
    assert stored["시간"].iloc[0] == "13:00:00"  # 원래 컬럼은 남긴다
    assert any("합쳐 `날짜 시간`" in note for note in meta.ingest_notes)


def test_txt_extension_is_sniffed(tmp_data_dir):
    meta = _ingest(tmp_data_dir, "plain", "x\ty\n1\t2\n3\t4\n", suffix=".txt")
    assert _kinds(meta) == {"x": ColumnKind.NUMERIC, "y": ColumnKind.NUMERIC}


class TestJson:
    def test_top_level_array_is_streamed(self, tmp_data_dir, monkeypatch):
        """배열을 작은 청크로 바꿔도(청크 경계가 문자열·이스케이프 중간) 같은 표가 된다."""
        from webchart.services.ingest import json_layout

        monkeypatch.setattr(json_layout, "ARRAY_CHUNK_BYTES", 7)
        rows = [
            {"ts": f"2024-01-02 13:00:{i:02d}", "v": i, "note": 'say "hi" \\ [{,}]'}
            for i in range(40)
        ]
        meta = _ingest(tmp_data_dir, "array", json.dumps(rows, indent=2), suffix=".json")

        stored = _stored("array")
        assert meta.row_count == 40
        assert _kinds(meta)["ts"] is ColumnKind.TIME
        assert stored["note"].iloc[0] == 'say "hi" \\ [{,}]'
        assert "JSON 배열을 행으로 읽었다" in meta.ingest_notes

    def test_array_reader_uses_bounded_chunks(self, tmp_path):
        """JsonArrayLines는 청크 크기만큼만 읽어 바꾼다 (파일 전체를 올리지 않는다)."""
        import io

        from webchart.services.ingest.json_layout import JsonArrayLines

        path = tmp_path / "big.json"
        path.write_text(json.dumps([{"v": i} for i in range(5_000)]))
        stream = JsonArrayLines(path, chunk_bytes=1024)
        reads = []
        original = stream._file.read
        stream._file.read = lambda size: reads.append(size) or original(size)  # type: ignore[method-assign]
        lines = io.BufferedReader(stream).read().decode().split("\n")
        assert max(reads) == 1024
        assert [json.loads(line) for line in lines if line.strip()][-1] == {"v": 4_999}

    def test_column_oriented_object(self, tmp_data_dir):
        document = {"ts": ["2024-01-02", "2024-01-03"], "v": [1.5, 2.5]}
        meta = _ingest(tmp_data_dir, "columns", json.dumps(document), suffix=".json")
        assert _kinds(meta) == {"ts": ColumnKind.TIME, "v": ColumnKind.NUMERIC}
        assert meta.row_count == 2

    def test_wrapped_records(self, tmp_data_dir):
        document = {"status": "ok", "data": [{"x": 1, "y": 2}, {"x": 2, "y": 4}]}
        meta = _ingest(tmp_data_dir, "wrapped", json.dumps(document, indent=2), suffix=".json")
        assert meta.row_count == 2
        assert "JSON 객체의 `data` 배열을 행으로 읽었다" in meta.ingest_notes

    def test_pretty_printed_objects(self, tmp_data_dir):
        text = "".join(json.dumps({"x": i, "y": i * 2}, indent=2) + "\n" for i in range(5))
        meta = _ingest(tmp_data_dir, "pretty", text, suffix=".json")
        assert meta.row_count == 5

    def test_numbers_as_strings_and_epoch_seconds(self, tmp_data_dir):
        lines = [{"time": 1704164645 + i, "price": f"{1000 + i:,}"} for i in range(3)]
        text = "".join(json.dumps(line) + "\n" for line in lines)
        meta = _ingest(tmp_data_dir, "json-loose", text, suffix=".jsonl")
        stored = _stored("json-loose")
        assert _kinds(meta) == {"time": ColumnKind.TIME, "price": ColumnKind.NUMERIC}
        assert stored["price"].tolist() == [1000.0, 1001.0, 1002.0]

    def test_unclosed_array_fails_clearly(self, tmp_data_dir):
        with pytest.raises(DatasetProcessingError, match="닫히지 않았다"):
            _ingest(tmp_data_dir, "broken", '[{"x": 1}, {"x": 2}', suffix=".json")


class TestExcel:
    def test_title_rows_and_empty_first_sheet(self, tmp_data_dir):
        path = tmp_data_dir / "uploads" / "book.xlsx"
        grid = [
            ["월간 판매 보고서", None, None],
            [None, None, None],
            ["일자", "매출", "비고"],
            [dt.datetime(2024, 1, 1), 1000, "a"],
            [dt.datetime(2024, 1, 2), "1,500", "b"],
            [dt.datetime(2024, 1, 3), 2000.5, None],
        ]
        with pd.ExcelWriter(path) as writer:
            pd.DataFrame().to_excel(writer, sheet_name="Empty", index=False)
            pd.DataFrame(grid).to_excel(writer, sheet_name="Data", index=False, header=False)

        meta = convert_to_parquet(path, "book")

        stored = _stored("book")
        assert _kinds(meta) == {
            "일자": ColumnKind.TIME,
            "매출": ColumnKind.NUMERIC,
            "비고": ColumnKind.OTHER,
        }
        assert stored["매출"].tolist() == [1000.0, 1500.0, 2000.5]
        assert "엑셀 앞 시트가 비어 있어 'Data' 시트를 읽었다" in meta.ingest_notes
        assert any(note.startswith("엑셀 앞의") for note in meta.ingest_notes)

    def test_renamed_xlsx_keeps_its_size_limit(self, tmp_data_dir, monkeypatch):
        """확장자만 .csv로 바꾼 xlsx도 xlsx 크기 상한을 지킨다 (통째로 메모리에 올리므로)."""
        path = tmp_data_dir / "uploads" / "renamed.csv"
        pd.DataFrame({"x": range(100)}).to_excel(path, index=False, engine="openpyxl")
        monkeypatch.setattr(settings, "max_xlsx_upload_size", 100)
        with pytest.raises(FileTooLargeError):
            convert_to_parquet(path, "renamed")


class TestOverrides:
    def test_overrides_beat_guesses(self, tmp_data_dir):
        text = "a|b\n1|2\n3|4\n"
        options = IngestOptions(delimiter="|", has_header=False)
        meta = _ingest(tmp_data_dir, "override", text, options=options)

        stored = _stored("override")
        assert list(stored.columns) == ["col_1", "col_2"]
        assert stored["col_1"].tolist() == ["a", "1", "3"]  # 헤더라고 추측했을 줄도 데이터다
        assert meta.ingest_notes == []  # 명시한 것은 추측이 아니다

    def test_explicit_encoding_skip_rows_and_decimal(self, tmp_data_dir):
        text = "제목\nx;y\n1;2,5\n2;3,5\n"
        options = IngestOptions(encoding="cp949", skip_rows=1, decimal=",", delimiter=";")
        meta = _ingest(tmp_data_dir, "explicit", text, options=options, encoding="cp949")
        assert _stored("explicit")["y"].tolist() == [2.5, 3.5]
        assert meta.ingest_notes == []

    def test_time_column_and_format(self, tmp_data_dir):
        text = "id,when,v\n3,02-01-2024 13h,1\n1,03-01-2024 14h,2\n2,yesterday,3\n"
        options = IngestOptions(time_column="when", time_format="%d-%m-%Y %Hh")
        meta = _ingest(tmp_data_dir, "forced", text, options=options)

        stored = _stored("forced")
        assert meta.sort_column == "when"  # 이미 오름차순인 id보다 지정한 시간 컬럼이 먼저다
        assert stored["when"].iloc[0] == pd.Timestamp("2024-01-02 13:00")
        assert "`when` 컬럼의 값 1개는 시간으로 읽지 못해 결측으로 두었다 (예: 'yesterday')" in (
            meta.ingest_notes
        )

    def test_time_column_without_readable_values_fails(self, tmp_data_dir):
        with pytest.raises(DatasetProcessingError, match="time_column"):
            _ingest(
                tmp_data_dir,
                "bad-forced",
                "a,b\nx,1\ny,2\n",
                options=IngestOptions(time_column="a"),
            )

    def test_missing_time_column_fails(self, tmp_data_dir):
        with pytest.raises(DatasetProcessingError, match="데이터에 없다"):
            _ingest(tmp_data_dir, "no-col", "a,b\n1,2\n", options=IngestOptions(time_column="z"))

    def test_extra_na_values(self, tmp_data_dir):
        options = IngestOptions(na_values=("-999",))
        _ingest(tmp_data_dir, "na", "x,y\n1,-999\n2,3\n", options=options)
        assert np.isnan(_stored("na")["y"].iloc[0])


def test_parquet_strings_are_not_loosely_converted(tmp_data_dir):
    """타입이 있는 원본(Parquet)은 만든 쪽이 정한 문자열 컬럼을 숫자로 바꾸지 않는다."""
    path = tmp_data_dir / "uploads" / "typed.parquet"
    pq.write_table(
        pa.table({"code": ["1,234", "5,678"], "ts": [1704164645000, 1704164646000]}), path
    )
    meta = convert_to_parquet(path, "typed")
    assert _kinds(meta) == {"code": ColumnKind.OTHER, "ts": ColumnKind.NUMERIC}
    assert meta.ingest_notes == []
