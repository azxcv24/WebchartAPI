"""인제스트 옵션 검사와 추측 기록 (services/ingest/ingest_options.py)."""

import pytest

from webchart.core.errors import DatasetProcessingError
from webchart.services.ingest.ingest_options import IngestOptions, IngestReport, with_ro


def test_from_mapping_parses_string_values_and_ignores_connector_keys():
    options = IngestOptions.from_mapping(
        {
            "encoding": "euc-kr",
            "delimiter": "semicolon",
            "header": "false",
            "skip_rows": "2",
            "decimal": ",",
            "na_values": "-999, n.a.",
            "time_column": "일시",
            "time_format": "%d/%m/%Y",
            "endpoint_url": "http://minio:9000",  # 커넥터 옵션은 무시한다
            "header_Authorization": "x",
        }
    )
    assert options == IngestOptions(
        encoding="euc_kr",
        delimiter=";",
        has_header=False,
        skip_rows=2,
        decimal=",",
        na_values=("-999", "n.a."),
        time_column="일시",
        time_format="%d/%m/%Y",
    )
    assert "-999" in options.all_na_values and "NA" in options.all_na_values


def test_from_form_merges_json_options_and_fields():
    form = {"options": '{"delimiter": "\\t", "header": true, "na_values": ["?"]}', "header": "no"}
    options = IngestOptions.from_form(form)
    assert options.delimiter == "\t"
    assert options.has_header is False  # 개별 필드가 JSON보다 우선한다
    assert options.na_values == ("?",)


@pytest.mark.parametrize(
    "values",
    [
        {"encoding": "no-such-codec"},
        {"delimiter": ";;"},
        {"header": "maybe"},
        {"skip_rows": "-1"},
        {"skip_rows": "1.5"},
        {"decimal": "'"},
        {"na_values": "[1, "},
    ],
)
def test_invalid_values_raise(values):
    with pytest.raises(DatasetProcessingError):
        IngestOptions.from_mapping(values)


def test_invalid_options_json_raises():
    with pytest.raises(DatasetProcessingError):
        IngestOptions.from_form({"options": "[1, 2]"})


def test_report_summarizes_coerced_values_after_notes():
    report = IngestReport()
    report.note("인코딩 CP949(EUC-KR)로 읽었다")
    report.note("인코딩 CP949(EUC-KR)로 읽었다")  # 같은 문장은 한 번
    report.count_coerced("v", "숫자로", 2, "oops")
    report.count_coerced("v", "숫자로", 3, "later")
    assert report.notes() == [
        "인코딩 CP949(EUC-KR)로 읽었다",
        "`v` 컬럼의 값 5개는 숫자로 읽지 못해 결측으로 두었다 (예: 'oops')",
    ]


@pytest.mark.parametrize(
    ("word", "expected"), [("탭", "탭으로"), ("공백", "공백으로"), ("';'", "';'로")]
)
def test_with_ro_particle(word, expected):
    assert with_ro(word) == expected


@pytest.mark.parametrize("codec", ["zlib_codec", "bz2", "base64", "rot13", "hex"])
def test_encoding_must_be_a_text_encoding(codec):
    """변환 코덱(압축 해제 등)은 작은 파일을 아주 크게 풀 수 있어 받지 않는다."""
    with pytest.raises(DatasetProcessingError, match="글자 인코딩"):
        IngestOptions.from_mapping({"encoding": codec})
