"""인제스트 옵션(사용자가 명시한 값)과 추측 기록(ingest_notes).

사용자가 대충 만든 파일도 받기 위해 인제스트는 인코딩·구분자·헤더·숫자 표기·시간 형식을
표본으로 추측한다. 추측은 틀릴 수 있으므로 두 가지를 지킨다.
- 사용자가 명시한 옵션이 항상 추측을 이긴다 (IngestOptions).
- 추측한 것은 모두 짧은 한국어 문장으로 남긴다 (IngestReport → DatasetMeta.ingest_notes).

옵션은 원격 연결 요청의 `options`(값이 문자열)와 업로드의 폼 필드·JSON `options` 필드로 받는다.
연결 요청의 `options`에는 커넥터 옵션(endpoint_url, header_<Name> 등)도 같이 들어 있으므로
여기서 모르는 키는 무시한다.
"""

import codecs
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from webchart.core.errors import DatasetProcessingError

# 인제스트 옵션 키 (API에 노출되는 이름)
OPTION_KEYS = (
    "encoding",
    "delimiter",
    "header",
    "skip_rows",
    "decimal",
    "na_values",
    "time_column",
    "time_format",
)

# 결측으로 읽는 표기. pyarrow 기본값에 사람이 손으로 만든 파일·엑셀에서 흔한 것을 더했다.
# 문자열 컬럼은 이 표기가 있어도 문자열 그대로 둔다. 숫자·시간으로 바꾸는 컬럼에서만 결측이 된다.
DEFAULT_NA_VALUES = (
    "",
    "#N/A",
    "#N/A N/A",
    "#NA",
    "-1.#IND",
    "-1.#QNAN",
    "-NaN",
    "-nan",
    "1.#IND",
    "1.#QNAN",
    "N/A",
    "NA",
    "NULL",
    "NaN",
    "n/a",
    "nan",
    "null",
    "None",
    "none",
    "-",
    "--",
    "?",
    "#VALUE!",
    "#DIV/0!",
    "#REF!",
    "#NAME?",
    "#NUM!",
    "#NULL!",
)

_DELIMITER_ALIASES = {
    "tab": "\t",
    "\\t": "\t",
    "comma": ",",
    "semicolon": ";",
    "pipe": "|",
    "space": " ",
}
_TRUE_WORDS = {"true", "1", "yes", "y", "on"}
_FALSE_WORDS = {"false", "0", "no", "n", "off"}
# skip_rows 상한: 실수로 큰 값을 주면 데이터 전체를 건너뛰게 된다
MAX_SKIP_ROWS = 10_000


@dataclass(frozen=True, slots=True)
class IngestOptions:
    """사용자가 명시한 인제스트 옵션. None이면 표본으로 추측한다.

    - `encoding`: 텍스트 인코딩 (Python 코덱 이름, 예: cp949)
    - `delimiter`: 텍스트 구분자 한 글자
    - `has_header`: 첫 줄(건너뛴 줄 다음)이 헤더인지
    - `skip_rows`: 헤더(헤더가 없으면 첫 데이터 행) 앞에서 건너뛸 줄 수
    - `decimal`: 숫자 표기의 소수점 ("." 또는 ","). 천 단위 구분 기호는 다른 하나다
    - `na_values`: 기본 결측 표기(DEFAULT_NA_VALUES)에 더할 표기
    - `time_column`: 시간으로 바꿀 컬럼. 지정하면 정렬(x축) 컬럼으로도 먼저 고른다
    - `time_format`: 시간 형식. strptime 형식(예: `%d/%m/%Y %H:%M`)이나
      `epoch_s`·`epoch_ms`·`epoch_us`·`epoch_ns`
    """

    encoding: str | None = None
    delimiter: str | None = None
    has_header: bool | None = None
    skip_rows: int | None = None
    decimal: str | None = None
    na_values: tuple[str, ...] = ()
    time_column: str | None = None
    time_format: str | None = None

    @property
    def all_na_values(self) -> list[str]:
        """기본 결측 표기 + 사용자 표기 (순서 유지, 중복 없음)."""
        return list(dict.fromkeys((*DEFAULT_NA_VALUES, *self.na_values)))

    @classmethod
    def from_mapping(cls, values: Mapping[str, Any]) -> "IngestOptions":
        """`options` 사전에서 인제스트 옵션만 골라 검사한다. 모르는 키는 무시한다.

        값은 문자열(원격 연결 요청)이나 JSON 값(업로드 `options`) 모두 받는다.
        잘못된 값은 DatasetProcessingError(422)다.
        """
        return cls(
            encoding=_parse_encoding(values.get("encoding")),
            delimiter=_parse_delimiter(values.get("delimiter")),
            has_header=_parse_bool("header", values.get("header")),
            skip_rows=_parse_skip_rows(values.get("skip_rows")),
            decimal=_parse_decimal(values.get("decimal")),
            na_values=_parse_na_values(values.get("na_values")),
            time_column=_parse_text("time_column", values.get("time_column")),
            time_format=_parse_text("time_format", values.get("time_format")),
        )

    @classmethod
    def from_form(cls, form: Mapping[str, Any]) -> "IngestOptions":
        """업로드 폼: JSON 문자열 `options` 필드와 개별 필드(encoding 등)를 합친다.

        같은 키가 둘 다 있으면 개별 필드가 이긴다. 파일 필드처럼 문자열이 아닌 값은 무시한다.
        """
        merged: dict[str, Any] = {}
        raw_options = form.get("options")
        if isinstance(raw_options, str) and raw_options.strip():
            try:
                parsed = json.loads(raw_options)
            except json.JSONDecodeError as error:
                raise DatasetProcessingError(f"options는 JSON 객체여야 한다: {error}") from error
            if not isinstance(parsed, dict):
                raise DatasetProcessingError("options는 JSON 객체여야 한다")
            merged.update(parsed)
        for key in OPTION_KEYS:
            value = form.get(key)
            if isinstance(value, str) and value != "":
                merged[key] = value
        return cls.from_mapping(merged)


class IngestReport:
    """인제스트 중 한 추측과 그 결과를 모은다. `notes()`가 DatasetMeta.ingest_notes가 된다.

    숫자·시간으로 바꾸지 못해 결측이 된 값은 배치마다 세고(count_coerced), 인제스트가 끝난 뒤
    컬럼마다 한 문장으로 붙인다. 표본 밖의 값 하나 때문에 대용량 인제스트 전체를 실패시키지 않는
    대신, 몇 개가 결측이 됐는지 숨기지 않기 위해서다.
    """

    def __init__(self) -> None:
        self._notes: list[str] = []
        self._explained: set[str] = set()
        self._coerced: dict[tuple[str, str], int] = {}
        self._coerced_examples: dict[tuple[str, str], str] = {}

    def note(self, text: str, column: str | None = None) -> None:
        """추측 하나를 기록한다 (같은 문장은 한 번만).

        column을 주면 그 컬럼의 변환은 이미 설명한 것으로 표시한다 (is_explained).
        """
        if text not in self._notes:
            self._notes.append(text)
        if column is not None:
            self._explained.add(column)

    def is_explained(self, column: str) -> bool:
        """column의 변환을 이미 설명했는가 (같은 컬럼에 대한 중복 기록을 피한다)."""
        return column in self._explained

    def count_coerced(self, column: str, target: str, count: int, example: str | None) -> None:
        """column에서 target("숫자로", "시간으로") 읽지 못해 결측이 된 값 count개를 더한다."""
        if count <= 0:
            return
        key = (column, target)
        self._coerced[key] = self._coerced.get(key, 0) + count
        if example is not None and key not in self._coerced_examples:
            self._coerced_examples[key] = example

    def notes(self) -> list[str]:
        """기록한 추측 + 결측이 된 값 요약."""
        summaries = []
        for (column, target), count in self._coerced.items():
            example = self._coerced_examples.get((column, target))
            suffix = f" (예: {_quote(example)})" if example is not None else ""
            summaries.append(
                f"`{column}` 컬럼의 값 {count:,}개는 {target} 읽지 못해 결측으로 두었다{suffix}"
            )
        return [*self._notes, *summaries]


def describe_delimiter(delimiter: str) -> str:
    """기록용 구분자 이름."""
    names = {"\t": "탭", " ": "공백"}
    return names.get(delimiter, repr(delimiter))


def with_ro(word: str) -> str:
    """조사 '(으)로'를 붙인다: 받침이 있으면(ㄹ 제외) '으로', 없거나 기호면 '로'."""
    last = word[-1:] or " "
    if "가" <= last <= "힣":
        final_consonant = (ord(last) - ord("가")) % 28
        if final_consonant not in (0, 8):
            return word + "으로"
    return word + "로"


def _quote(value: str, limit: int = 40) -> str:
    text = value if len(value) <= limit else value[:limit] + "…"
    return repr(text)


def _parse_text(key: str, value: Any) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise DatasetProcessingError(f"{key}는 문자열이어야 한다")
    return value


def _parse_encoding(value: Any) -> str | None:
    text = _parse_text("encoding", value)
    if text is None:
        return None
    try:
        info = codecs.lookup(text)
    except LookupError as error:
        raise DatasetProcessingError(f"알 수 없는 encoding: {text!r}") from error
    # 글자 인코딩만 받는다. zlib_codec·base64_codec·rot_13 같은 변환 코덱은 작은 파일을 아주 크게
    # 풀 수 있다 (압축 폭탄)
    if not getattr(info, "_is_text_encoding", True):
        raise DatasetProcessingError(f"글자 인코딩이 아니다: {text!r}")
    return info.name


def _parse_delimiter(value: Any) -> str | None:
    text = _parse_text("delimiter", value)
    if text is None:
        return None
    delimiter = _DELIMITER_ALIASES.get(text.lower(), text)
    if len(delimiter) != 1 or delimiter in '\r\n"':
        raise DatasetProcessingError(
            f"delimiter는 한 글자여야 한다 (또는 tab, comma, semicolon, pipe): {text!r}"
        )
    return delimiter


def _parse_bool(key: str, value: Any) -> bool | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    word = str(value).strip().lower()
    if word in _TRUE_WORDS:
        return True
    if word in _FALSE_WORDS:
        return False
    raise DatasetProcessingError(f"{key}는 true 또는 false여야 한다: {value!r}")


def _parse_skip_rows(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        count = int(value)
    except (TypeError, ValueError) as error:
        raise DatasetProcessingError(f"skip_rows는 0 이상의 정수여야 한다: {value!r}") from error
    if isinstance(value, float | bool) or not 0 <= count <= MAX_SKIP_ROWS:
        raise DatasetProcessingError(f"skip_rows는 0~{MAX_SKIP_ROWS} 정수여야 한다: {value!r}")
    return count


def _parse_decimal(value: Any) -> str | None:
    text = _parse_text("decimal", value)
    if text is None:
        return None
    if text not in (".", ","):
        raise DatasetProcessingError(f"decimal은 '.' 또는 ','여야 한다: {text!r}")
    return text


def _parse_na_values(value: Any) -> tuple[str, ...]:
    """목록, JSON 배열 문자열, 쉼표로 나눈 문자열을 받는다."""
    if value is None or value == "":
        return ()
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("["):
            try:
                value = json.loads(text)
            except json.JSONDecodeError as error:
                message = f"na_values JSON 배열을 읽지 못했다: {error}"
                raise DatasetProcessingError(message) from error
        else:
            return tuple(token.strip() for token in text.split(",") if token.strip())
    if isinstance(value, list) and all(isinstance(token, str | int | float) for token in value):
        return tuple(str(token) for token in value)
    raise DatasetProcessingError("na_values는 문자열 목록이어야 한다")
