"""텍스트 표(CSV·TSV·TXT)의 모양을 앞부분 표본으로 추측한다: 인코딩, 구분자, 제목 줄, 헤더.

확장자를 믿지 않고 내용으로 판단한다 (`.csv`인데 `;`로 나뉜 유럽식 엑셀 내보내기, `.txt` 등).
읽는 양은 파일 크기와 무관하게 SNIFF_BYTES + 표본 창 몇 개다 (엔진 원칙: 메모리 일정).
사용자가 옵션으로 명시한 값은 추측하지 않고 그대로 쓴다.

판단 규칙 (확신할 때만 기본값에서 벗어난다)
- 인코딩: BOM이 있으면 BOM대로. 없으면 앞부분과 파일 곳곳의 표본 창이 **모두** UTF-8로 풀리면
  UTF-8, 모두 CP949로 풀리면 CP949(EUC-KR의 상위 집합, 한국어 엑셀 기본). 둘 다 아니면 Latin-1로
  읽고(바이트를 잃지 않는다) 그렇게 읽었다고 기록한다.
- 구분자: `,` `;` 탭 `|` 각각으로 표본을 나눠, 줄마다 칸 수가 가장 일정한 것(칸 2개 이상).
  똑같이 일정하면 짝이 안 맞는 따옴표가 덜 생기는 것, 칸이 숫자처럼 보이는 것, 확장자 기본값
  순으로 고른다. `1,5;2,5`처럼 소수점이 쉼표인 파일은 `,`와 `;` 모두 일정하게 나뉘지만 `;`로
  나눠야 칸이 숫자(`1,5`)가 된다.
- 제목 줄: 맨 앞에서 빈 줄, 칸이 하나뿐인 글자 줄(“판매 보고서”), 칸 수가 표의 절반도 안 되는
  글자 줄은 건너뛴다 (최대 MAX_TITLE_LINES줄). 숫자가 있는 줄은 데이터일 수 있어 건너뛰지 않는다.
- 헤더: 첫 줄의 글자 칸 아래가 숫자·시간이면 헤더다. 그런 칸이 없고 첫 줄에 숫자·시간 칸이
  있으면 헤더가 아니다 (이름을 col_1, col_2…로 붙인다). 모두 글자면 헤더로 본다.
"""

import codecs
import csv
import io
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from webchart.services.ingest.ingest_options import (
    DEFAULT_NA_VALUES,
    IngestOptions,
    IngestReport,
    describe_delimiter,
    with_ro,
)

# 인코딩 판단에 쓰는 앞부분 크기 (바이트)
SNIFF_BYTES = 1 << 20
# 파일 뒤쪽에서 인코딩을 다시 확인하는 표본 창 (크기, 개수). 앞부분이 ASCII뿐인 파일 대비
SNIFF_WINDOW_BYTES = 64 << 10
SNIFF_WINDOWS = 4
# 구분자·헤더 판단에 쓰는 레코드 수
SNIFF_RECORDS = 200
# 앞에서 건너뛸 수 있는 제목 줄 수 상한
MAX_TITLE_LINES = 30

DELIMITERS = ("\t", ";", "|", ",")  # 같은 점수면 앞의 것을 고른다 (데이터에 잘 안 나오는 순)

# 숫자처럼 보이는 칸: 부호, 통화 기호, 천 단위 구분, 소수점(. 또는 ,), 지수, %·원
_NUMBER_LIKE = re.compile(
    r"^[+-]?\s*[$€£¥₩]?\s*[+-]?(?:\d[\d,.]*|[.,]\d+)(?:[eE][+-]?\d+)?\s*(?:%|원)?$"
)
# 시간처럼 보이는 칸 (헤더 판단용으로 느슨하게)
_TIME_LIKE = re.compile(
    r"^(?:\d{4}\s*[-/.년]\s*\d{1,2}|\d{1,2}\s*[-/.]\s*\d{1,2}\s*[-/.]\s*\d{2,4}|\d{1,2}:\d{2}"
    r"|(?:오전|오후|AM|PM)\s*\d{1,2}:\d{2})"
)
# 소수점이 쉼표인 숫자 (천 단위 묶음 `1,234`와 구별되는 것만: 쉼표 뒤가 3자리가 아니다)
_DECIMAL_COMMA = re.compile(r"^[+-]?\d+,(?:\d{1,2}|\d{4,})$")
_DECIMAL_DOT = re.compile(r"^[+-]?\d+\.\d+$")


@dataclass(frozen=True, slots=True)
class TextLayout:
    """텍스트 표를 pyarrow로 읽을 설정.

    - `encoding`: pyarrow ReadOptions(encoding=)에 넘길 코덱 이름 (UTF-8이면 변환하지 않는다)
    - `skip_rows`: 헤더(헤더가 없으면 첫 데이터 행) 앞에서 건너뛸 **물리적 줄** 수
    - `decimal`: pyarrow가 숫자를 읽을 때 쓰는 소수점 ("." 또는 ",")
    """

    encoding: str
    delimiter: str
    skip_rows: int
    has_header: bool
    column_count: int
    decimal: str


def sniff_text_layout(
    path: Path, options: IngestOptions, default_delimiter: str, report: IngestReport
) -> TextLayout:
    """텍스트 표의 모양을 추측하고, 추측한 것을 report에 남긴다."""
    if options.encoding is not None:
        encoding = options.encoding
    else:
        encoding, encoding_note = detect_encoding(path)
        if encoding_note:
            report.note(encoding_note)

    text = _decode_head(path, encoding)
    if options.delimiter is not None:
        delimiter = options.delimiter
    else:
        delimiter = sniff_delimiter(text, default_delimiter)
        if delimiter != default_delimiter:
            report.note(f"구분자를 {with_ro(describe_delimiter(delimiter))} 읽었다")

    records = parse_records(text, delimiter)
    cells = [record.cells for record in records]
    start = (
        _start_for_skip(records, options.skip_rows)
        if options.skip_rows is not None
        else count_title_rows(cells)
    )
    skip_lines = records[start].line_index if start < len(records) else 0
    if options.skip_rows is not None:
        skip_lines = options.skip_rows
    elif start > 0 and any(_non_empty(record.cells) for record in records[:start]):
        report.note(f"앞의 {skip_lines}줄(제목 등)을 건너뛰었다")

    body = cells[start:]
    if options.has_header is not None:
        has_header = options.has_header
    else:
        has_header = looks_like_header(body[0], body[1:]) if body else True
    column_count = len(body[0]) if body else 0
    if not has_header and options.has_header is None and column_count:
        report.note(f"첫 줄이 헤더가 아니라고 보고 컬럼 이름을 col_1~col_{column_count}로 붙였다")

    decimal = options.decimal or _sniff_decimal(body[1 if has_header else 0 :], delimiter)
    if decimal == "," and options.decimal is None:
        report.note("소수점을 ','로 읽었다")
    seen_na = _na_tokens_in_numeric_columns(body[1 if has_header else 0 :], options)
    if seen_na:
        report.note("결측으로 읽은 표기: " + ", ".join(repr(token) for token in seen_na))
    return TextLayout(encoding, delimiter, skip_lines, has_header, column_count, decimal)


def detect_encoding(path: Path) -> tuple[str, str | None]:
    """(코덱 이름, 기록할 문장 또는 None). UTF-8(BOM 포함)이면 문장이 없다."""
    with open(path, "rb") as file:
        head = file.read(SNIFF_BYTES)
        size = file.seek(0, io.SEEK_END)
        windows = _read_windows(file, size) if size > len(head) else []
    is_whole_file = size <= len(head)

    if head.startswith(codecs.BOM_UTF8):
        return "utf-8", None  # pyarrow가 BOM을 건너뛴다
    if head.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return "utf-16", "인코딩 UTF-16(BOM)으로 읽었다"
    utf16 = _utf16_without_bom(head)
    if utf16 is not None:
        return utf16, f"인코딩 {utf16.upper()}(BOM 없음)으로 읽었다"
    for encoding, note in (
        ("utf-8", None),
        ("cp949", "인코딩 CP949(EUC-KR)로 읽었다"),
    ):
        if _decodes(head, encoding, is_final=is_whole_file) and all(
            _decodes(window, encoding, is_final=True) for window in windows
        ):
            return encoding, note
    return "latin-1", (
        "인코딩을 UTF-8·CP949로 읽을 수 없어 Latin-1로 읽었다. 글자가 깨졌다면 encoding 옵션을 준다"
    )


@dataclass(frozen=True, slots=True)
class Record:
    """표본의 레코드 하나. line_index는 이 레코드가 시작하는 물리적 줄 번호(0부터)."""

    line_index: int
    cells: list[str]


def parse_records(text: str, delimiter: str, limit: int = SNIFF_RECORDS) -> list[Record]:
    """표본 문자열을 csv 규칙(따옴표 포함)으로 나눈다. 잘린 마지막 레코드는 버린다."""
    reader = csv.reader(io.StringIO(text), delimiter=delimiter, quotechar='"')
    records: list[Record] = []
    line_index = 0
    try:
        for cells in reader:
            records.append(Record(line_index, cells))
            line_index = reader.line_num
            if len(records) >= limit:
                break
    except csv.Error:
        pass  # 표본 끝에서 따옴표가 잘렸다
    return records


def sniff_delimiter(text: str, default: str) -> str:
    """줄마다 칸 수가 가장 일정한 구분자. 후보가 없으면(칸이 하나뿐) default.

    점수 순서: 칸 수 일관성 → 짝 없는 따옴표가 적은 쪽(따옴표 안의 구분자로 잘못 나누지 않았다)
    → 숫자처럼 보이는 칸이 많은 쪽(`1,5;2,5`는 `;`로 나눠야 칸이 숫자가 된다) → 확장자 기본값
    → DELIMITERS 순서.
    """
    best: tuple[float, ...] | None = None
    chosen = default
    for rank, delimiter in enumerate(DELIMITERS):
        rows = [record.cells for record in parse_records(text, delimiter)]
        counts = [len(cells) for cells in rows if _non_empty(cells)]
        if not counts:
            continue
        mode, mode_count = Counter(counts).most_common(1)[0]
        if mode < 2:
            continue
        consistency = mode_count / len(counts)
        cells = [cell for row in rows for cell in row if cell.strip()]
        total = max(len(cells), 1)
        stray_quotes = sum('"' in cell for cell in cells) / total
        numeric = sum(classify_cell(cell) in ("number", "time") for cell in cells) / total
        preference = 1 if delimiter == default else -rank
        score = (consistency, -stray_quotes, numeric, preference)
        if best is None or score > best:
            best, chosen = score, delimiter
    return chosen


def count_title_rows(rows: list[list[str]]) -> int:
    """맨 앞의 제목·빈 줄 수. 이 줄들을 건너뛰면 헤더(또는 데이터)가 시작한다."""
    counts = [len(cells) for cells in rows if _non_empty(cells)]
    if not counts:
        return 0
    width = Counter(counts).most_common(1)[0][0]
    for index, cells in enumerate(rows[:MAX_TITLE_LINES]):
        if not _is_title_like(cells, width):
            return index
    return 0  # 앞부분 전체가 제목처럼 보이면 판단하지 않는다


def looks_like_header(first: list[str], rest: list[list[str]]) -> bool:
    """첫 줄이 헤더인가: 글자 칸 아래가 숫자·시간이면 헤더, 첫 줄에 숫자·시간이 있으면 아니다."""
    header_votes = 0
    data_votes = 0
    for index, cell in enumerate(first):
        kind = classify_cell(cell)
        column_kinds = [classify_cell(row[index]) for row in rest if index < len(row)]
        column_kinds = [k for k in column_kinds if k not in ("empty", "na")]
        dominant = Counter(column_kinds).most_common(1)[0][0] if column_kinds else None
        if kind in ("number", "time"):
            data_votes += 1
        elif kind == "text" and dominant in ("number", "time"):
            header_votes += 1
    return header_votes > 0 or data_votes == 0


def classify_cell(cell: str) -> str:
    """헤더·제목 판단용 칸 분류: empty | na | number | time | text."""
    text = cell.strip()
    if not text:
        return "empty"
    if text in DEFAULT_NA_VALUES:
        return "na"
    if _TIME_LIKE.match(text):
        return "time"
    if _NUMBER_LIKE.match(text):
        return "number"
    return "text"


def _is_title_like(cells: list[str], width: int) -> bool:
    filled = [cell for cell in cells if cell.strip()]
    if not filled:
        return True  # 빈 줄
    kinds = {classify_cell(cell) for cell in filled}
    if kinds & {"number", "time"}:
        return False  # 숫자가 있으면 데이터일 수 있다
    if len(filled) == 1 and width >= 2:
        return True
    return len(cells) < width and len(filled) * 2 <= width


def _start_for_skip(records: list[Record], skip_lines: int) -> int:
    """명시한 skip_rows(물리적 줄) 다음에 시작하는 레코드 번호."""
    for index, record in enumerate(records):
        if record.line_index >= skip_lines:
            return index
    return len(records)


def _sniff_decimal(rows: list[list[str]], delimiter: str) -> str:
    """pyarrow에 넘길 소수점. `,`가 소수점으로만 쓰인 게 분명할 때만 ","다.

    쉼표 구분 파일에서는 쉼표가 든 숫자가 따옴표 안에 있어 천 단위 구분일 가능성이 높으므로
    판단하지 않는다 (컬럼별 숫자 표기 추측이 맡는다, text_numbers.py).
    """
    if delimiter == ",":
        return "."
    cells = [cell.strip() for row in rows for cell in row]
    has_comma = any(_DECIMAL_COMMA.match(cell) for cell in cells)
    has_dot = any(_DECIMAL_DOT.match(cell) for cell in cells)
    return "," if has_comma and not has_dot else "."


def _na_tokens_in_numeric_columns(rows: list[list[str]], options: IngestOptions) -> list[str]:
    """숫자·시간 컬럼에서 본 결측 표기 (빈 칸 제외). 기록용."""
    na_values = set(options.all_na_values) - {""}
    width = max((len(row) for row in rows), default=0)
    seen: dict[str, None] = {}
    for index in range(width):
        column = [row[index].strip() for row in rows if index < len(row)]
        kinds = Counter(classify_cell(cell) for cell in column if cell not in na_values)
        kinds.pop("empty", None)
        if not kinds or kinds.most_common(1)[0][0] not in ("number", "time"):
            continue
        for cell in column:
            if cell in na_values:
                seen[cell] = None
    return list(seen)


def _non_empty(cells: list[str]) -> bool:
    return any(cell.strip() for cell in cells)


def _decode_head(path: Path, encoding: str) -> str:
    """앞부분을 문자열로. 잘린 마지막 줄은 버린다 (파일이 더 길 때)."""
    with open(path, "rb") as file:
        head = file.read(SNIFF_BYTES)
        is_whole_file = not file.read(1)
    decoder = codecs.getincrementaldecoder(encoding)(errors="replace")
    text = decoder.decode(head, final=is_whole_file)
    text = text.removeprefix("\ufeff")
    if not is_whole_file and "\n" in text:
        text = text[: text.rindex("\n") + 1]
    return text


def _read_windows(file: io.BufferedReader, size: int) -> list[bytes]:
    """파일 뒤쪽 곳곳의 표본 창. 첫 줄바꿈 다음부터 마지막 줄바꿈까지만 쓴다.

    줄바꿈(0x0A)은 UTF-8 멀티바이트나 CP949 두 번째 바이트에 나오지 않으므로, 줄 경계에서
    자르면 글자 중간에서 시작하지 않는다.
    """
    windows = []
    for index in range(1, SNIFF_WINDOWS + 1):
        offset = max(SNIFF_BYTES, size * index // SNIFF_WINDOWS - SNIFF_WINDOW_BYTES)
        file.seek(offset)
        block = file.read(SNIFF_WINDOW_BYTES)
        first, last = block.find(b"\n"), block.rfind(b"\n")
        if 0 <= first < last:
            windows.append(block[first + 1 : last + 1])
    return windows


def _decodes(data: bytes, encoding: str, is_final: bool) -> bool:
    """data가 encoding으로 오류 없이 풀리는가. is_final=False면 끝의 잘린 글자는 봐준다."""
    try:
        codecs.getincrementaldecoder(encoding)().decode(data, final=is_final)
    except UnicodeDecodeError:
        return False
    return True


def _utf16_without_bom(head: bytes) -> str | None:
    """BOM 없는 UTF-16: ASCII 글자의 짝 바이트가 0이라 0이 한쪽 자리에만 몰린다."""
    sample = head[:4096]
    if len(sample) < 16:
        return None
    even_zeros = sample[0::2].count(0) / (len(sample) / 2)
    odd_zeros = sample[1::2].count(0) / (len(sample) / 2)
    if odd_zeros > 0.4 and even_zeros < 0.05:
        return "utf-16-le"
    if even_zeros > 0.4 and odd_zeros < 0.05:
        return "utf-16-be"
    return None
