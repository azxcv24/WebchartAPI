"""텍스트 표 모양 추측: 인코딩, 구분자, 제목 줄, 헤더 (services/ingest/text_layout.py)."""

import pytest

from webchart.services.ingest import text_layout
from webchart.services.ingest.ingest_options import IngestOptions, IngestReport
from webchart.services.ingest.text_layout import (
    count_title_rows,
    detect_encoding,
    looks_like_header,
    sniff_delimiter,
    sniff_text_layout,
)


def _layout(tmp_path, data: bytes, options: IngestOptions | None = None, suffix: str = ".csv"):
    path = tmp_path / f"data{suffix}"
    path.write_bytes(data)
    report = IngestReport()
    default = "\t" if suffix == ".tsv" else ","
    layout = sniff_text_layout(path, options or IngestOptions(), default, report)
    return layout, report.notes()


class TestEncoding:
    def test_plain_utf8_has_no_note(self, tmp_path):
        path = tmp_path / "a.csv"
        path.write_text("이름,값\n가,1\n", encoding="utf-8")
        assert detect_encoding(path) == ("utf-8", None)

    def test_utf8_bom(self, tmp_path):
        path = tmp_path / "a.csv"
        path.write_bytes("이름,값\n가,1\n".encode("utf-8-sig"))
        assert detect_encoding(path) == ("utf-8", None)

    def test_cp949(self, tmp_path):
        path = tmp_path / "a.csv"
        path.write_bytes("날짜,지역\n2024-01-01,서울\n".encode("cp949"))
        encoding, note = detect_encoding(path)
        assert encoding == "cp949"
        assert "CP949" in note

    def test_utf16_with_and_without_bom(self, tmp_path):
        path = tmp_path / "a.csv"
        path.write_bytes("x,y\n1,가\n2,나\n".encode("utf-16"))
        assert detect_encoding(path)[0] == "utf-16"
        path.write_bytes("x,y\n1,2\n3,4\n5,6\n".encode("utf-16-le"))
        assert detect_encoding(path)[0] == "utf-16-le"

    def test_late_non_utf8_bytes_are_found_by_windows(self, tmp_path, monkeypatch):
        """앞부분이 ASCII뿐이어도 뒤쪽 표본 창에서 CP949를 찾는다."""
        monkeypatch.setattr(text_layout, "SNIFF_BYTES", 256)
        monkeypatch.setattr(text_layout, "SNIFF_WINDOW_BYTES", 128)
        head = "x,label\n" + "".join(f"{i},a\n" for i in range(200))
        tail = "".join(f"{i},서울\n" for i in range(200))
        path = tmp_path / "a.csv"
        path.write_bytes(head.encode("ascii") + tail.encode("cp949"))
        assert detect_encoding(path)[0] == "cp949"

    def test_undecodable_falls_back_to_latin1_with_note(self, tmp_path):
        path = tmp_path / "a.csv"
        path.write_bytes(b"x,y\n1,\xff\xfe\xfa\n")
        encoding, note = detect_encoding(path)
        assert encoding == "latin-1"
        assert "encoding" in note


class TestDelimiter:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("a,b,c\n1,2,3\n4,5,6\n", ","),
            ("a;b;c\n1;2;3\n4;5;6\n", ";"),
            ("a\tb\n1\t2\n", "\t"),
            ("a|b\n1|2\n", "|"),
            # 소수점이 쉼표: ','로도 일정하게 나뉘지만 ';'로 나눠야 칸이 숫자가 된다
            ("1,5;2,5\n3,5;4,5\n", ";"),
            # 따옴표 안의 ';'로 나누지 않는다
            ('1,"a;b",2\n3,"c;d",4\n', ","),
            # 칸이 하나뿐이면 기본값
            ("value\n1\n2\n", ","),
        ],
    )
    def test_sniff(self, text, expected):
        assert sniff_delimiter(text, ",") == expected

    def test_tsv_extension_with_commas_is_read_as_commas(self, tmp_path):
        layout, notes = _layout(tmp_path, b"x,y\n1,2\n3,4\n", suffix=".tsv")
        assert layout.delimiter == ","
        assert notes == ["구분자를 ','로 읽었다"]


class TestTitleAndHeader:
    def test_title_rows_are_skipped(self, tmp_path):
        data = "판매 보고서\n작성: 영업팀\n\n날짜,매출\n2024-01-01,100\n2024-01-02,200\n"
        layout, notes = _layout(tmp_path, data.encode())
        assert layout.skip_rows == 3
        assert layout.has_header
        assert "앞의 3줄(제목 등)을 건너뛰었다" in notes

    def test_excel_style_title_with_empty_cells(self):
        rows = [["Report", "", ""], ["a", "b", "c"], ["1", "2", "3"]]
        assert count_title_rows(rows) == 1

    def test_numeric_first_row_is_not_a_title(self):
        rows = [["1", "", ""], ["2", "3", "4"], ["5", "6", "7"]]
        assert count_title_rows(rows) == 0

    def test_header_detection(self):
        assert looks_like_header(["ts", "v"], [["2024-01-01", "1"], ["2024-01-02", "2"]])
        assert not looks_like_header(["2024-01-01", "1"], [["2024-01-02", "2"]])
        assert looks_like_header(["name", "city"], [["kim", "seoul"]])  # 모두 글자면 헤더
        # 글자 칸 하나가 숫자 컬럼 위에 있으면 헤더다
        assert looks_like_header(["2024", "value"], [["2023", "1.5"], ["2022", "2.5"]])

    def test_no_header_gets_generated_names_note(self, tmp_path):
        layout, notes = _layout(tmp_path, b"1,2,3\n4,5,6\n")
        assert not layout.has_header
        assert layout.column_count == 3
        assert any("col_1~col_3" in note for note in notes)

    def test_explicit_options_win(self, tmp_path):
        options = IngestOptions(
            encoding="latin-1", delimiter="|", has_header=False, skip_rows=1, decimal=","
        )
        layout, notes = _layout(tmp_path, b"junk\na|b\n1|2\n", options)
        assert (layout.encoding, layout.delimiter, layout.skip_rows) == ("latin-1", "|", 1)
        assert not layout.has_header
        assert layout.decimal == ","
        assert notes == []


def test_decimal_comma_with_semicolons(tmp_path):
    layout, notes = _layout(tmp_path, b"a;b\n1,5;2\n3,25;4\n")
    assert (layout.delimiter, layout.decimal) == (";", ",")
    assert "소수점을 ','로 읽었다" in notes


def test_na_tokens_seen_in_numeric_columns_are_noted(tmp_path):
    _, notes = _layout(tmp_path, b"x,y,label\n1,2,a\n2,-,-\n3,#DIV/0!,b\n")
    assert "결측으로 읽은 표기: '-', '#DIV/0!'" in notes
